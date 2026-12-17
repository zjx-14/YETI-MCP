#!/usr/bin/env python3
"""Deaminase BAM -> pseudo-cutsite BED / .cuts.

Port of utils/deaminase_pseudocutsite.py + utils/deaminase_edit_sites.py.

WHY THIS STAGE EXISTS
---------------------
A deaminase library does not record cleavage. DddA deaminates cytosines in
accessible DNA, so the signal is a C->T mismatch against the reference (G->A on
the minus strand) at the edited base — there is no cut, and therefore no 5' end
to shift. Every caller in this registry except ACCESS-ATAC reads cut sites, so
none of them can consume a deaminase BAM directly.

Upstream's answer is to convert: scan for edit sites, then emit each one as a 1bp
record so a cut-site caller sees the edit positions as if they were cuts. The
resulting BAM is registered under `assay = "pseudo-cutsite"`, which
drivers/_lib/assay.sh already recognises and correctly leaves unshifted — the
record coordinate IS the signal, so the +4/-5 Tn5 arithmetic must not be applied.

Without this stage the MCP recognised that assay label but had no way to produce
such a file, so deaminase support existed only for ACCESS-ATAC.

WHAT COUNTS AS AN EDIT
----------------------
Aligned to ACCESS-ATAC's own bam_to_bw_access.get_edit_count: walking the
read/reference alignment, ref C -> query T is a plus-strand edit and ref G ->
query A a minus-strand edit, recorded at the reference position.

A site is kept only where coverage reaches --min-coverage. That threshold is what
separates an edit from a sequencing error: a lone C->T in one read of one is
indistinguishable from noise, and unfiltered these dominate the output.

Where a position carries edits on both strands, BOTH rows are emitted — they are
separate observations, and collapsing them would halve the signal at exactly the
positions with most evidence.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

# pysam and numpy are imported where used, not at module scope, so this file can
# be imported for testing outside the container that provides them.


def log(m: str) -> None:
    sys.stderr.write(f"[pseudocutsite] {m}\n")


def _missing_scan_modules() -> list[str]:
    """numpy and pysam must already be in this interpreter."""
    missing: list[str] = []
    for name in ("numpy", "pysam"):
        try:
            __import__(name)
        except ImportError:
            missing.append(name)
    return missing


def scan_region_edit_signals(bam, chrom: str, start: int, end: int):
    """One fetch pass: per-base edit counts, coverage, and per-strand counts."""
    import numpy as np

    length = end - start
    if length <= 0:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64), {}

    edit_arr = np.zeros(length, dtype=np.int64)
    cov_arr = np.zeros(length, dtype=np.int64)
    strand_counts: dict[tuple[int, str], int] = defaultdict(int)

    for read in bam.fetch(reference=chrom, start=start, end=end):
        if read.reference_end is None:
            continue
        lo = max(read.reference_start, start)
        hi = min(read.reference_end, end)
        for pos in range(lo, hi):
            cov_arr[pos - start] += 1

        # get_reference_sequence needs MD tags; without them there is no way to
        # know what the reference base was, and every edit call would be wrong.
        try:
            ref_seq = read.get_reference_sequence().upper()
        except ValueError:
            continue
        qry_seq = (read.query_sequence or "").upper()
        if len(ref_seq) != len(qry_seq):
            continue

        ref_start = read.reference_start
        for i, (rb, qb) in enumerate(zip(ref_seq, qry_seq)):
            if rb == "C" and qb == "T":
                strand = "+"
            elif rb == "G" and qb == "A":
                strand = "-"
            else:
                continue
            site = ref_start + i
            if start <= site < end:
                edit_arr[site - start] += 1
                strand_counts[(site, strand)] += 1

    return edit_arr, cov_arr, dict(strand_counts)


def filtered_sites_in_region(bam, chrom: str, start: int, end: int,
                             *, min_coverage: int):
    """BED6-ish rows (chrom, start, end, score, strand) for one region."""
    length = end - start
    if length <= 0:
        return []
    edit_arr, cov_arr, strand_counts = scan_region_edit_signals(bam, chrom, start, end)

    rows = []
    for off in range(length):
        if edit_arr[off] <= 0 or cov_arr[off] < min_coverage:
            continue
        pos = start + off
        plus_n = strand_counts.get((pos, "+"), 0)
        minus_n = strand_counts.get((pos, "-"), 0)
        if plus_n:
            rows.append((chrom, pos, pos + 1, int(plus_n), "+"))
        if minus_n:
            rows.append((chrom, pos, pos + 1, int(minus_n), "-"))
        if not plus_n and not minus_n:
            # counted as an edit but attributed to neither strand: keep it rather
            # than drop signal, on the plus strand by convention (upstream does
            # the same).
            rows.append((chrom, pos, pos + 1, int(edit_arr[off]), "+"))
    return rows


def expand_by_depth(rows):
    """One 1bp row per EDIT, not one per site.

    The aggregated BED carries the edit count in column 5, and `bedtools
    bedtobam` emits exactly one record per row — so without this every site
    becomes a single read and the count is discarded. A position with 30 edits
    and one with 1 become indistinguishable, which erases the quantitative
    signal a cut-site caller works from: measured on a 20kb fixture, 60 sites at
    depth 30 produced a 60-read BAM at 0.003 reads/bp and every caller returned
    zero footprints.

    Upstream expands the same way — its benchmark samples are named
    "<sample>_deaminase_pseudocutsite_EXPANDED" for exactly this reason.
    """
    out = []
    for chrom, start, end, score, strand in rows:
        if score <= 0:
            continue
        base = site_name(chrom, start, strand)
        for i in range(score):
            out.append((chrom, start, end, base if score == 1 else f"{base}:{i}",
                        1, strand))
    return out


def cutsite_workload(*, n_sites: int, n_edits: int, n_rows: int, expanded: bool) -> dict:
    """Name the scan count. Expanded rows are cut sites, not reads or alignments."""
    return {
        "unit": "cut_sites",
        "n_cut_sites": int(n_edits),
        "n_sites": int(n_sites),
        "n_edits": int(n_edits),
        "n_rows_written": int(n_rows),
        "expanded_by_depth": bool(expanded),
        "n_reads": None,
        "note": (
            "n_cut_sites counts deaminase edits. It is not a read count, "
            "an alignment count, or a cell count."
        ),
    }


def site_name(chrom: str, start: int, strand: str) -> str:
    """Unique per row — upstream needs this for samtools --subsample."""
    return f"{chrom}:{start}:{strand}"


def read_regions(path: Path) -> list[tuple[str, int, int]]:
    out = []
    for line in path.read_text(errors="replace").splitlines():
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
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bam", required=True, help="deaminase BAM (needs MD tags)")
    p.add_argument("--peaks", required=True, help="regions to scan")
    p.add_argument("--outdir", required=True)
    p.add_argument("--min-coverage", type=int, default=10)
    p.add_argument("--max-regions", type=int, default=0)
    p.add_argument("--no-expand", action="store_true",
                   help="keep one row per SITE with the count in column 5, rather "
                        "than one row per edit. The aggregated form loses depth "
                        "once converted to BAM.")
    a = p.parse_args()
    missing = _missing_scan_modules()
    if missing:
        log(
            "ERROR: deaminase edit scan requires "
            + ", ".join(missing)
            + f" in {sys.executable}."
        )
        log(
            "This interpreter does not switch to the system Python "
            "or user site-packages."
        )
        return 3
    for k in ("bam", "peaks", "outdir"):
        if getattr(a, k).startswith("{"):
            log(f"ERROR: --{k} was not substituted: {getattr(a, k)}")
            return 2

    outdir = Path(a.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    regions = read_regions(Path(a.peaks))
    if a.max_regions:
        regions = regions[:a.max_regions]
    if not regions:
        log(f"ERROR: no usable regions in {a.peaks}")
        return 3
    log(f"scanning {len(regions)} region(s), min_coverage={a.min_coverage}")

    import pysam

    rows = []
    with pysam.AlignmentFile(a.bam, "rb") as bam:
        # A BAM without MD tags yields no reference sequence and therefore no
        # edits at all — indistinguishable from "no signal". Check once up front
        # rather than return a confident zero.
        #
        # Judge the FRACTION of what was actually sampled, not an absolute count.
        # A fixed threshold silently stops working on any file smaller than it:
        # with 120 reads and a cutoff of 150 this guard could never fire, and the
        # run fell through to "zero edit sites — no signal, or raise coverage",
        # blaming the data for a missing tag.
        n_md_missing = sampled = 0
        for read in bam.fetch(until_eof=True):
            if sampled >= 200:
                break
            sampled += 1
            if not read.has_tag("MD"):
                n_md_missing += 1
        if sampled and n_md_missing >= 0.9 * sampled:
            log("ERROR: reads carry no MD tag, so the reference base is unknown and")
            log("       no C->T edit can be identified. Run `samtools calmd` first;")
            log("       without it this stage would report zero edits from real data.")
            return 3

        for i, (chrom, start, end) in enumerate(regions):
            try:
                rows.extend(filtered_sites_in_region(bam, chrom, start, end,
                                                     min_coverage=a.min_coverage))
            except (ValueError, KeyError):
                continue          # chromosome absent from the BAM
            if (i + 1) % 500 == 0:
                log(f"  {i+1}/{len(regions)} regions, {len(rows)} sites")

    rows.sort(key=lambda r: (r[0], r[1], r[4]))
    n_sites = len(rows)
    n_edits = sum(r[3] for r in rows)
    emit = rows if a.no_expand else expand_by_depth(rows)

    bed = outdir / "pseudo_cutsite.bed"
    with bed.open("w") as fh:
        if a.no_expand:
            for chrom, s, e, score, strand in emit:
                fh.write(f"{chrom}\t{s}\t{e}\t{site_name(chrom, s, strand)}\t{score}\t{strand}\n")
        else:
            for chrom, s, e, name, score, strand in emit:
                fh.write(f"{chrom}\t{s}\t{e}\t{name}\t{score}\t{strand}\n")
    cuts = outdir / "pseudo_cutsite.cuts"
    with cuts.open("w") as fh:
        for r in emit:
            fh.write(f"{r[0]}\t{r[1]}\t{r[2]}\t.\t.\t{r[-1]}\n")

    n_plus = sum(1 for r in rows if r[4] == "+")
    summary = cutsite_workload(
        n_sites=n_sites, n_edits=n_edits, n_rows=len(emit), expanded=not a.no_expand,
    )
    summary.update({
        "n_plus": n_plus, "n_minus": n_sites - n_plus,
        "n_regions": len(regions), "min_coverage": a.min_coverage,
        "bed": str(bed), "cuts": str(cuts),
    })
    (outdir / "pseudo_cutsite.summary.json").write_text(json.dumps(summary, indent=2))
    log(f"{n_sites} pseudo-cutsite sites ({n_plus} +, {n_sites-n_plus} -), "
        f"{n_edits} edits -> {len(emit)} rows"
        + ("" if a.no_expand else " (expanded by depth)") + f" -> {bed}")
    if not rows:
        log("WARNING: zero edit sites. Either the library carries no deaminase")
        log("         signal, or --min-coverage is above the depth in these regions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

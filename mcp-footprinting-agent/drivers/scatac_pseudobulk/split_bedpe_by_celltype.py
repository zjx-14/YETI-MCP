#!/usr/bin/env python3
"""Split a per-sample snATAC BEDPE fragment file into per-cell-type BEDPE shards.

Route-B ("faithful") prep for datasets shipped as BEDPE fragments + a nucleus
annotation table (e.g. GSE244618, Li *Science* 2023, human brain snATAC).

Unlike ``aggregate_fragments.py`` (which consumes 10x ``fragments.tsv.gz`` and
reconstructs a collapsed BEDPE), this keeps the ORIGINAL BEDPE lines so both
mate blocks are preserved for ``bedtools bedpetobam`` downstream.

Input BEDPE (10 columns, as in GSE244618)::

    chr1 start1 end1 chr2 start2 end2 readname score strand1 strand2

The cell barcode is the first ``:``-delimited field of the readname column
(e.g. ``AAACTACCAGAAACCCGAGATA:A01535:55:HTY2NDRXY:1:1101:29984:3975``).
The ``sample -> barcode -> celltype`` map is scoped to THIS sample, because 10x
barcodes are only unique within a library.

Output::

    <outdir>/<slug>.bedpe.gz       per-cell-type shard (gzip, original lines)
    <outdir>/stats.tsv             slug \t celltype \t n_frags \t n_cells

One shard directory per sample avoids concurrent writers; stage 2 concatenates
the per-sample shards per cell type.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from pathlib import Path


def log(msg: str) -> None:
    sys.stderr.write(f"[split_bedpe] {msg}\n")


def celltype_slug(cell_type: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", cell_type.strip())
    return s.strip("_") or "celltype"


def open_maybe_gz(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def load_sample_map(ann_table: Path, sample: str) -> dict[str, str]:
    """barcode -> celltype for one sample from a ``sample \\t barcode \\t celltype`` TSV."""
    mapping: dict[str, str] = {}
    with open_maybe_gz(ann_table) as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            if parts[0] == "sample" and parts[2] == "celltype":
                continue  # header
            if parts[0] != sample:
                continue
            bc = parts[1].strip()
            ct = parts[2].strip()
            if bc and ct and bc not in mapping:
                mapping[bc] = ct
    return mapping


def barcode_of(readname: str) -> str:
    return readname.split(":", 1)[0]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bedpe", type=Path, required=True,
                    help="per-sample BEDPE (.bedpe[.gz])")
    ap.add_argument("--ann-table", type=Path, required=True,
                    help="nucleus annotation: sample\\tbarcode\\tcelltype TSV")
    ap.add_argument("--sample", required=True,
                    help="sample id matching both the annotation 'sample' column "
                         "and the BEDPE filename suffix")
    ap.add_argument("--outdir", type=Path, required=True,
                    help="output dir for this sample's per-cell-type shards")
    ap.add_argument("--max-lines", type=int, default=None,
                    help="early stop after N data lines (smoke tests)")
    args = ap.parse_args()

    bedpe = args.bedpe.expanduser().resolve()
    ann = args.ann_table.expanduser().resolve()
    out_dir = args.outdir.expanduser().resolve()
    if not bedpe.is_file():
        log(f"bedpe not found: {bedpe}")
        return 2
    if not ann.is_file():
        log(f"annotation table not found: {ann}")
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)

    sample_map = load_sample_map(ann, args.sample)
    if not sample_map:
        log(f"no annotation rows for sample {args.sample!r}")
        return 3

    writers: dict[str, object] = {}
    slug_to_ct: dict[str, str] = {}
    frag_counts: dict[str, int] = {}
    cell_sets: dict[str, set[str]] = {}
    n_lines = n_kept = n_unmapped = 0

    try:
        with open_maybe_gz(bedpe) as fin:
            for line in fin:
                if not line.strip():
                    continue
                n_lines += 1
                if args.max_lines is not None and n_lines > args.max_lines:
                    break
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 7:
                    continue
                bc = barcode_of(parts[6])
                ct = sample_map.get(bc)
                if ct is None:
                    n_unmapped += 1
                    continue
                slug = celltype_slug(ct)
                if slug not in writers:
                    slug_to_ct[slug] = ct
                    frag_counts[slug] = 0
                    cell_sets[slug] = set()
                    # "wt": one task per sample dir, so overwrite is idempotent
                    # (append would duplicate shards on a rerun).
                    writers[slug] = gzip.open(out_dir / f"{slug}.bedpe.gz",
                                              "wt", encoding="utf-8")
                writers[slug].write(line if line.endswith("\n") else line + "\n")
                frag_counts[slug] += 1
                cell_sets[slug].add(bc)
                n_kept += 1
    finally:
        for w in writers.values():
            w.close()

    stats = out_dir / "stats.tsv"
    with stats.open("w", encoding="utf-8") as fh:
        fh.write("slug\tcelltype\tn_frags\tn_cells\n")
        for slug in sorted(slug_to_ct):
            fh.write(f"{slug}\t{slug_to_ct[slug]}\t{frag_counts[slug]}\t"
                     f"{len(cell_sets[slug])}\n")

    summary = {
        "sample": args.sample,
        "bedpe": str(bedpe),
        "n_lines": n_lines,
        "n_kept_frags": n_kept,
        "n_unmapped_barcode": n_unmapped,
        "n_celltypes": len(slug_to_ct),
        "n_barcodes_mapped": sum(len(s) for s in cell_sets.values()),
        "stats": str(stats),
    }
    (out_dir / "split_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    log(f"{args.sample}: {n_kept}/{n_lines} frags kept, "
        f"{len(slug_to_ct)} cell types, {n_unmapped} barcodes unmapped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Rewrite a BAM so that every read's 5'-most aligned base IS its Tn5 cut site.

For callers that read the BAM themselves and expose no assay switch (PIQ, and
Wellington on a pyDNase build without ``-A``), the only way to hand them
ATAC/scATAC/deaminase data correctly is to move the reads. See ``_lib/assay.sh``
for why the correction is needed.

We shift POS alone and leave the CIGAR untouched. That is deliberate: shifting a
whole alignment by ``d`` moves BOTH of its ends by ``d``, so the + strand read
start lands on ``start + 4`` and the - strand read's last aligned base lands on
``(end - 1) - 4`` — exactly the two cut sites the conventional "+4/-5" read shift
defines (see ``_lib/assay.sh`` for why the cut-position form of that shift is
symmetric). Trimming the CIGAR instead (deeptools' ``--ATACshift``) yields the
same 5' ends while also preserving fragment length; we do not need that here and
soft-clip surgery would risk corrupting the alignments.

The output is therefore correct for cut-site consumers and NOT a fragment-accurate
re-alignment: do not reuse it for coverage or insert-size work.

Because POS moves by up to 4 bp the output is no longer coordinate-sorted; the
caller (``run_assay_shift_bam.sh``) sorts and indexes it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pysam

sys.path.insert(0, str(Path(__file__).resolve().parent))
from assay_shift import cut_offsets, describe, is_tn5, normalize_assay  # noqa: E402


def shift_bam(src: Path, dst: Path, assay: str) -> tuple[int, int]:
    """Write *src* to *dst* with Tn5-corrected positions. Returns (kept, dropped)."""
    plus, minus = cut_offsets(assay)
    kept = dropped = 0
    with pysam.AlignmentFile(str(src), "rb") as fin:
        lengths = dict(zip(fin.references, fin.lengths))
        with pysam.AlignmentFile(str(dst), "wb", template=fin) as fout:
            for read in fin:
                if read.is_unmapped or read.reference_id < 0:
                    # Unplaced reads carry no cut site; keep them verbatim so the
                    # header/record count stays faithful to the input.
                    fout.write(read)
                    kept += 1
                    continue
                delta = minus if read.is_reverse else plus
                new_start = read.reference_start + delta
                ref_len = lengths.get(read.reference_name, 0)
                if new_start < 0 or new_start + read.reference_length > ref_len:
                    # Shifted off the end of the contig — a handful of reads at
                    # chromosome boundaries. Dropping beats emitting an invalid
                    # coordinate that samtools will reject later.
                    dropped += 1
                    continue
                read.reference_start = new_start
                if read.is_paired and read.next_reference_id >= 0:
                    mate_delta = minus if read.mate_is_reverse else plus
                    read.next_reference_start = max(0, read.next_reference_start + mate_delta)
                    # An FR pair loses |plus| + |minus| bases of span; keep the
                    # sign so downstream mate-pair logic still agrees.
                    span = plus - minus
                    if read.template_length > span:
                        read.template_length -= span
                    elif read.template_length < -span:
                        read.template_length += span
                fout.write(read)
                kept += 1
    return kept, dropped


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bam", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--assay", default=None)
    p.add_argument("--tag", default="assay-shift", help="log prefix")
    a = p.parse_args()

    from assay_shift import AssayUnresolved
    try:
        sys.stderr.write(f"[{a.tag}] {describe(a.assay)}\n")
    except AssayUnresolved as exc:
        sys.stderr.write(f"[{a.tag}] ERROR: {exc}\n")
        return 2
    if not is_tn5(a.assay):
        sys.stderr.write(f"[{a.tag}] {normalize_assay(a.assay)} needs no shift — nothing to do\n")
        return 0

    a.out.parent.mkdir(parents=True, exist_ok=True)
    kept, dropped = shift_bam(a.bam, a.out, a.assay)
    sys.stderr.write(f"[{a.tag}] shifted {kept} read(s) -> {a.out}"
                     + (f" ({dropped} dropped at contig edges)" if dropped else "") + "\n")
    if kept == 0:
        sys.stderr.write(f"[{a.tag}] ERROR: no reads survived the shift\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

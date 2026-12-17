#!/usr/bin/env python3
"""Invert HINT ``--atac-seq`` Tn5 +4/−5 so a cut-centered BAM can use ATAC mode.

Port of ``pipelines/hint/unshift_tn5_bam.py``. Cell Ranger fragment
coordinates are already +4/−5; this restores the raw 5′ ends so ``--atac-seq``
can apply that shift itself and still use the ATAC cleavage model.
RGT-HINT ``--atac-seq`` both (1) applies +4 to forward 5′ / −5 to reverse 5′ and
(2) uses the ATAC cleavage PDM. Switching to ``--dnase-seq`` skips the shift but
also drops the ATAC bias model. For ``tn5_corrected`` BAMs, restore the raw 5′
ends here, then run ``rgt-hint footprinting --atac-seq``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Hardcoded in RGT-HINT --atac-seq (not [benchmark.main.atac_cuts_shift]).
HINT_ATAC_FWD_5P_SHIFT = 4
HINT_ATAC_REV_5P_SHIFT = -5

SAM_UNMAPPED = 0x4
SAM_REVERSE = 0x10
SAM_MATE_UNMAPPED = 0x8
SAM_MATE_REVERSE = 0x20


def pos_delta(is_reverse: bool) -> int:
    """Delta for BAM POS / PNEXT (leftmost coordinate) to invert HINT --atac-seq."""
    if is_reverse:
        return -HINT_ATAC_REV_5P_SHIFT
    return -HINT_ATAC_FWD_5P_SHIFT


def sort_and_index_cmd(
    unsorted_bam: Path,
    out_bam: Path,
    *,
    threads: int,
    tmp_prefix: Path,
) -> str:
    """samtools sort then index. Reverse-shift disorderes coordinates."""
    n = max(1, int(threads))
    return (
        f"samtools sort -@ {n} -T '{tmp_prefix}' -o '{out_bam}' '{unsorted_bam}' "
        f"&& samtools index '{out_bam}'"
    )


def transform_sam_alignment(
    flag: int,
    pos: int,
    pnext: int,
    tlen: int,
) -> tuple[int, int, int, int] | None:
    """Return updated (flag, pos, pnext, tlen), or None to drop the read.

    ``pos`` / ``pnext`` are SAM 1-based coordinates.
    """
    if flag & SAM_UNMAPPED:
        return flag, pos, pnext, tlen
    d = pos_delta(bool(flag & SAM_REVERSE))
    new_pos = pos + d
    if new_pos < 1:
        return None
    new_pnext = pnext
    new_tlen = tlen
    mate_mapped = pnext > 0 and not (flag & SAM_MATE_UNMAPPED)
    if mate_mapped:
        md = pos_delta(bool(flag & SAM_MATE_REVERSE))
        new_pnext = pnext + md
        if new_pnext < 1:
            new_pnext = 1
        if tlen != 0:
            new_tlen = tlen + (md - d)
    return flag, new_pos, new_pnext, new_tlen


def transform_sam_line(line: str) -> str | None:
    if not line or line.startswith("@"):
        return line
    fields = line.rstrip("\n").split("\t")
    if len(fields) < 9:
        return line
    try:
        flag = int(fields[1])
        pos = int(fields[3])
        pnext = int(fields[7])
        tlen = int(fields[8])
    except ValueError:
        return line
    updated = transform_sam_alignment(flag, pos, pnext, tlen)
    if updated is None:
        return None
    _, new_pos, new_pnext, new_tlen = updated
    fields[3] = str(new_pos)
    fields[7] = str(new_pnext)
    fields[8] = str(new_tlen)
    return "\t".join(fields) + "\n"


def unshift_sam_stream(src, dst) -> tuple[int, int]:
    n_in = 0
    n_drop = 0
    for line in src:
        if line.startswith("@"):
            dst.write(line if line.endswith("\n") else line + "\n")
            continue
        n_in += 1
        out = transform_sam_line(line)
        if out is None:
            n_drop += 1
            continue
        dst.write(out if out.endswith("\n") else out + "\n")
    return n_in, n_drop


def unshift_bam(bam_in: Path, bam_out: Path) -> tuple[int, int]:
    import pysam

    n_in = 0
    n_drop = 0
    with pysam.AlignmentFile(str(bam_in), "rb") as src:
        with pysam.AlignmentFile(str(bam_out), "wb", header=src.header) as dst:
            for read in src:
                n_in += 1
                if read.is_unmapped:
                    dst.write(read)
                    continue
                d = pos_delta(bool(read.is_reverse))
                start = int(read.reference_start or 0) + d
                if start < 0:
                    n_drop += 1
                    continue
                read.reference_start = start
                if (
                    not read.mate_is_unmapped
                    and read.next_reference_start is not None
                    and read.next_reference_start >= 0
                ):
                    md = pos_delta(bool(read.mate_is_reverse))
                    nstart = int(read.next_reference_start) + md
                    read.next_reference_start = max(0, nstart)
                    if read.template_length:
                        read.template_length = int(read.template_length) + (md - d)
                dst.write(read)
    return n_in, n_drop


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bam-in", type=Path, default=None)
    p.add_argument("--bam-out", type=Path, default=None)
    args = p.parse_args(argv)
    if args.bam_in is None:
        n_in, n_drop = unshift_sam_stream(sys.stdin, sys.stdout)
        print(f"unshift_tn5: alignments={n_in} dropped={n_drop}", file=sys.stderr)
        return 0
    if args.bam_out is None:
        p.error("--bam-out is required with --bam-in")
    args.bam_out.parent.mkdir(parents=True, exist_ok=True)
    n_in, n_drop = unshift_bam(args.bam_in, args.bam_out)
    print(f"unshift_tn5: alignments={n_in} dropped={n_drop} out={args.bam_out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""CLI: infer PeakSeq merlen from a BAM (runs samtools view inside container)."""

from __future__ import annotations

import subprocess
import sys
from collections import Counter
from pathlib import Path

# Standalone copy in outdir: readlen.py sits beside this script.
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from readlen import (  # noqa: E402
    MIN_TRUSTED_INFERRED_READLEN,
    ReadlenInferenceError,
    infer_peakseq_readlen,
    tally_sam_line,
)


def main() -> None:
    if len(sys.argv) < 2:
        print("usage: infer_readlen.py <bam> [min_len] [min_evidence]", file=sys.stderr)
        sys.exit(2)
    bam = sys.argv[1]
    min_len = int(sys.argv[2]) if len(sys.argv) > 2 else 6
    min_evidence = int(sys.argv[3]) if len(sys.argv) > 3 else 100

    seq_len: Counter[int] = Counter()
    tlen_all: Counter[int] = Counter()
    tlen_star: Counter[int] = Counter()
    cigar_m: Counter[int] = Counter()

    proc = subprocess.Popen(
        ["samtools", "view", "-F", "0x4", bam],
        stdout=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        tally_sam_line(
            line.rstrip("\n").split("\t"),
            min_len=min_len,
            seq_len=seq_len,
            tlen_all=tlen_all,
            tlen_star=tlen_star,
            cigar_m=cigar_m,
        )
    code = proc.wait()
    if code not in (0, None):
        print(f"infer_readlen: samtools view exited {code}", file=sys.stderr)
        sys.exit(code or 1)

    try:
        rl, source = infer_peakseq_readlen(
            seq_len,
            tlen_all,
            tlen_star,
            cigar_m,
            min_len=min_len,
            min_trusted=MIN_TRUSTED_INFERRED_READLEN,
            min_evidence=min_evidence,
        )
    except ReadlenInferenceError as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)

    print(f"{rl}\t{source}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
PeakSeq mappability build — Python 3 port of /opt/PeakSeq/compile.py.

The dnase2tf image ships PeakSeq binaries under /opt/PeakSeq but only the legacy
compile.py (Python 2). This script reproduces the same shell pipeline and optional
parallelism over the oligoFindPLFFile cross-product (merlen passed to PeakSeq).
"""

from __future__ import annotations

import glob
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed


def run_cmd(cmd: str, *, fatal: bool = True) -> int:
    print(cmd, flush=True)
    ret = subprocess.call(cmd, shell=True)
    if ret != 0:
        print(f"peakseq_compile: command failed (exit {ret}): {cmd}", file=sys.stderr)
        if fatal:
            sys.exit(ret)
    return ret


def get_fa_basenames() -> list[str]:
    pat = re.compile(r"(.+)\.fa$")
    names: list[str] = []
    for f in glob.glob("*.fa"):
        m = pat.match(f)
        if m:
            names.append(m.group(1))
    return sorted(names)


def fasta_length(fa_path: str) -> int:
    """Total sequence length in a FASTA file (ignores header lines)."""
    n = 0
    with open(fa_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith(">"):
                continue
            n += len(line.strip())
    return n


def main() -> None:
    if len(sys.argv) < 2:
        print("usage: peakseq_compile.py <merlen> [parallel_jobs]", file=sys.stderr)
        sys.exit(1)
    merlen = int(sys.argv[1])
    n_jobs = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    fas = get_fa_basenames()
    if not fas:
        print("peakseq_compile: no *.fa in cwd", file=sys.stderr)
        sys.exit(1)

    fa_lengths = {fa: fasta_length(f"{fa}.fa") for fa in fas}
    for fa, length in fa_lengths.items():
        if length < merlen:
            print(
                f"peakseq_compile: warning: {fa}.fa length {length} < merlen {merlen}; "
                "oligoFindPLFFile pairs involving this chromosome will be skipped",
                file=sys.stderr,
            )

    for fa in fas:
        run_cmd(f"chr2hash {fa}.fa")

    tasks = [(fa1, fa2) for fa1 in fas for fa2 in fas]

    def one_oligo(pair: tuple[str, str]) -> None:
        fa1, fa2 = pair
        out = f"{fa1}x{fa2}.out"
        if fa_lengths[fa1] < merlen or fa_lengths[fa2] < merlen:
            # mergeOligoCounts expects every cross-product file; write empty placeholder.
            open(out, "w", encoding="utf-8").close()
            return
        ret = run_cmd(
            f"oligoFindPLFFile {fa1}.fa {fa2}.fa {merlen} 0 0 1 1 > {out}",
            fatal=False,
        )
        if ret != 0:
            print(
                f"peakseq_compile: oligoFindPLFFile failed for {fa1}x{fa2} "
                f"(exit {ret}); writing empty {out}",
                file=sys.stderr,
            )
            open(out, "w", encoding="utf-8").close()

    if n_jobs <= 1:
        for t in tasks:
            one_oligo(t)
    else:
        with ThreadPoolExecutor(max_workers=n_jobs) as pool:
            futures = [pool.submit(one_oligo, t) for t in tasks]
            for fu in as_completed(futures):
                fu.result()

    for fa in fas:
        outs = " ".join(f"{f}x{fa}.out" for f in fas)
        run_cmd(f"mergeOligoCounts {outs} > {fa}b.out")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Split the shared genome FASTA into per-chromosome files for PeakSeq.

Writes chrN.fa under assemseqdir. If chr1.fa is already there, the directory
is left unchanged. This is the DNase2TF sequence input, not a pipeline tree.
"""

from __future__ import annotations

import argparse
from pathlib import Path

_KEEP = {f"chr{i}" for i in range(1, 23)} | {"chrX", "chrY", "chrM"}


def split_fasta(genome: Path, dest: Path) -> int:
    dest.mkdir(parents=True, exist_ok=True)
    if (dest / "chr1.fa").is_file():
        print(f"[assemseq] {dest}/chr1.fa already present; not splitting")
        return 0
    written = 0
    handle = None
    try:
        with genome.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith(">"):
                    if handle:
                        handle.close()
                        handle = None
                    name = line[1:].split()[0]
                    if name == "MT":
                        name = "chrM"
                    elif not name.startswith("chr") and name in {str(i) for i in range(1, 23)} | {"X", "Y", "M"}:
                        name = "chr" + name
                    if name not in _KEEP:
                        continue
                    handle = (dest / f"{name}.fa").open("w", encoding="utf-8")
                    handle.write(f">{name}\n")
                    written += 1
                elif handle:
                    handle.write(line)
    finally:
        if handle:
            handle.close()
    if written == 0:
        raise SystemExit(f"[assemseq] no primary chromosomes in {genome}")
    print(f"[assemseq] wrote {written} chromosome FASTA files to {dest}")
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--genome", required=True)
    parser.add_argument("--assemseqdir", required=True)
    args = parser.parse_args()
    genome = args.genome
    dest = args.assemseqdir
    if not genome or genome.startswith("{") or not dest or dest.startswith("{"):
        raise SystemExit("[assemseq] --genome and --assemseqdir are required")
    split_fasta(Path(genome), Path(dest))


if __name__ == "__main__":
    main()

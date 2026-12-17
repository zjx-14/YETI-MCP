#!/usr/bin/env python3
"""Split a DNase2TF compact file into per-chromosome files (port of pipeline step7).

Uses the verbatim compact.py helpers. dnase2tf_cli.R reads <prefix>_chr1.txt, etc.

Usage: dnase2tf_split.py <compact.txt> <outdir> <stem>
"""
from __future__ import annotations

import sys
from pathlib import Path

from compact import is_valid_compact_fields, sanitize_compact_file


def main() -> int:
    if len(sys.argv) < 4:
        sys.stderr.write("usage: dnase2tf_split.py <compact.txt> <outdir> <stem>\n")
        return 2
    compact = Path(sys.argv[1])
    outdir = Path(sys.argv[2])
    stem = sys.argv[3]
    if not compact.is_file():
        sys.stderr.write(f"compact not found: {compact}\n")
        return 1
    try:
        sanitize_compact_file(compact, sample_name=stem)
    except TypeError:
        sanitize_compact_file(compact)  # older signature
    except ValueError as e:
        sys.stderr.write(f"sanitize failed: {e}\n")
        return 1

    # fresh split
    for stale in outdir.glob(f"{stem}_chr*.txt"):
        try:
            stale.unlink()
        except OSError:
            pass

    handles: dict[str, object] = {}
    skipped = 0
    try:
        with compact.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                fields = line.rstrip("\n\r").split("\t")
                if not is_valid_compact_fields(fields):
                    if fields and fields[0]:
                        skipped += 1
                    continue
                chrom = fields[0]
                if chrom not in handles:
                    handles[chrom] = (outdir / f"{stem}_{chrom}.txt").open("w", encoding="utf-8")
                handles[chrom].write(line)
    finally:
        for h in handles.values():
            try:
                h.close()
            except OSError:
                pass
    n = len(list(outdir.glob(f"{stem}_chr*.txt")))
    if n == 0:
        sys.stderr.write("no per-chromosome compact files produced\n")
        return 1
    print(f"[dnase2tf-split] {n} per-chr files (skipped {skipped} non-data rows) -> {outdir}/{stem}_chr*.txt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

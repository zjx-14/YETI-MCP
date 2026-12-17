#!/usr/bin/env python3
"""Merge Neph per-chromosome fp2012 outputs into footprints.bed.

Port of pipelines/neph_benchmark/neph_bed.py:merge_footprints_bed.
fp2012 columns 2/3 are core start/end; score is -FOS (col5); higher = more significant.
Chrom comes from the filename: {prefix}.{chrom}.footprints.txt.

Usage: neph_merge_bed.py <fp_dir> <footprints.bed> [fos_max]

The omitted cap is 0.95, pipeline ``[tools.neph] footprint_filter_mode=fos_cutoff``
(``fos_cutoff``). Pass ``none`` to keep every fp2012 interval.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _parse(line: str):
    parts = line.strip().split()
    if len(parts) < 5:
        return None
    try:
        start, end, fos = int(parts[1]), int(parts[2]), float(parts[4])
    except ValueError:
        return None
    if end <= start:
        return None
    return start, end, -fos


def _chrom(path: Path):
    name = path.name
    if not name.endswith(".footprints.txt"):
        return None
    stem = name[: -len(".footprints.txt")]
    return stem.rsplit(".", 1)[-1] if "." in stem else None


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: neph_merge_bed.py <fp_dir> <out.bed> [fos_max]", file=sys.stderr)
        return 2
    fp_dir, out_bed = Path(sys.argv[1]), Path(sys.argv[2])
    # fa2921f resolve_fos_merge_cap when footprint_filter_mode is fos_cutoff.
    raw_cap = sys.argv[3] if len(sys.argv) > 3 else "0.95"
    fos_max = None if raw_cap.strip().lower() in {"", "none", "off"} else float(raw_cap)
    out_bed.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_bed.with_suffix(".tmp.bed")
    n = 0
    with tmp.open("w", encoding="utf-8") as fout:
        for fp_file in sorted(fp_dir.glob("*.footprints.txt")):
            chrom = _chrom(fp_file)
            if not chrom:
                continue
            with fp_file.open(encoding="utf-8", errors="replace") as fin:
                for line in fin:
                    if not line.strip() or line.startswith("#"):
                        continue
                    parsed = _parse(line)
                    if parsed is None:
                        continue
                    start, end, score = parsed
                    if fos_max is not None and -score > fos_max:
                        continue
                    fout.write(f"{chrom}\t{start}\t{end}\t.\t{score:.6g}\t.\n")
                    n += 1
    if n == 0:
        out_bed.write_text("", encoding="utf-8")
        tmp.unlink(missing_ok=True)
        print(f"[neph] 0 footprints -> {out_bed}")
        return 0
    with out_bed.open("w", encoding="utf-8") as fout:
        s = subprocess.Popen(["sort", "-k1,1", "-k2,2n", "-k3,3n", str(tmp)], stdout=subprocess.PIPE)
        subprocess.run(["uniq"], stdin=s.stdout, stdout=fout)
        s.wait()
    tmp.unlink(missing_ok=True)
    print(f"[neph] {n} footprints -> {out_bed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

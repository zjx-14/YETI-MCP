"""Build sorted unique BED3 from HINT footprint BED.

PINNED by drivers/_vendor_pipeline/sync_manifest.txt — sync_vendor_pipeline.py
does not overwrite this file. ldsc_cli calls build_footprints_3; MAIN_CHR
filtering stays here.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from pipelines.benchmark_evaluate.evaluate import MAIN_CHR


def count_bed3_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    n = 0
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("track") or s.startswith("browser"):
                continue
            parts = s.split("\t")
            if len(parts) >= 3:
                n += 1
    return n


def build_footprints_3(hint_bed: Path, out_bed3: Path) -> int:
    """
    Extract cols 1–3 from HINT BED, sort, uniq → footprints_3.bed.
    Returns line count.
    """
    out_bed3.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_bed3.with_suffix(".tmp.bed")
    with hint_bed.open(encoding="utf-8", errors="replace") as fin, tmp.open(
        "w", encoding="utf-8"
    ) as fout:
        for line in fin:
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("track") or s.startswith("browser"):
                continue
            parts = s.split("\t")
            if len(parts) < 3:
                continue
            try:
                int(parts[1])
                int(parts[2])
            except ValueError:
                continue
            if parts[0] not in MAIN_CHR:
                continue
            fout.write(f"{parts[0]}\t{parts[1]}\t{parts[2]}\n")
    sort = subprocess.Popen(
        ["sort", "-k1,1", "-k2,2n", "-k3,3n", str(tmp)],
        stdout=subprocess.PIPE,
    )
    assert sort.stdout is not None
    with out_bed3.open("w", encoding="utf-8") as fout:
        uniq = subprocess.Popen(["uniq"], stdin=sort.stdout, stdout=fout)
        sort.stdout.close()
        rc_u = uniq.wait()
        rc_s = sort.wait()
    tmp.unlink(missing_ok=True)
    if rc_u != 0 or rc_s != 0:
        raise RuntimeError(f"sort/uniq failed for {hint_bed} (sort={rc_s}, uniq={rc_u})")
    return count_bed3_lines(out_bed3)

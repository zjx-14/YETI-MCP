#!/usr/bin/env python3
"""CLI: assess footprints.bed and write qc into footprints.summary.json."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from footprint_qc import assess_footprints


def _parse_bed(path: Path) -> tuple[list[list], int]:
    rows: list[list] = []
    malformed = 0
    for line in path.read_text(errors="replace").splitlines():
        if not line.strip() or line.startswith(("#", "track", "browser")):
            continue
        f = line.rstrip("\r").split("\t")
        while len(f) > 3 and f[-1] == "":
            f.pop()
        if len(f) < 3:
            malformed += 1
            continue
        try:
            s, e = int(f[1]), int(f[2])
        except ValueError:
            malformed += 1
            continue
        if e <= s:
            malformed += 1
            continue
        rows.append([f[0], s, e] + f[3:])
    return rows, malformed


def _refresh_descriptor(summary: dict, bed: Path, rows: list[list], malformed: int,
                        qc) -> None:
    """Re-derive the descriptive fields from the BED that was just assessed.

    The CLI used to write only ``summary["qc"]`` and leave the rest of the file
    alone. ``footprints.bed`` can be replaced (caller re-run, or swapping to the
    official no-extend(5) call set), and then the file contradicted itself: the
    top-level block still described the previous BED while ``qc`` described the
    current one. Anything reading ``n_footprints``/``median_width`` off the
    summary got a stale number with no sign it was stale.
    """
    metrics = qc.metrics or {}
    widths = [int(r[2]) - int(r[1]) for r in rows]
    summary["path"] = str(bed)
    summary["n_footprints"] = len(rows)
    summary["malformed_rows_dropped"] = malformed
    summary["median_width"] = metrics.get("median_width")
    summary["total_bp"] = sum(widths)
    summary["chromosomes"] = metrics.get("n_chromosomes")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--outdir", required=True, help="Run directory with footprints.bed")
    p.add_argument("--bed", default="", help="Override BED path")
    p.add_argument("--caller", default="")
    p.add_argument("--fail-on-qc", action="store_true", help="exit 3 when qc status is fail")
    args = p.parse_args()

    outdir = Path(args.outdir)
    bed = Path(args.bed) if args.bed else outdir / "footprints.bed"
    summary_path = outdir / "footprints.summary.json"
    summary: dict = {}
    if summary_path.is_file():
        try:
            summary = json.loads(summary_path.read_text())
        except (OSError, ValueError):
            summary = {}

    caller = (args.caller or summary.get("caller") or "").strip().lower()
    if not bed.is_file():
        qc = assess_footprints([], caller=caller)
        _refresh_descriptor(summary, bed, [], 0, qc)
        summary["qc"] = qc.as_dict()
        summary_path.write_text(json.dumps(summary, indent=2))
        print(json.dumps(qc.as_dict(), indent=2))
        return 3 if qc.status == "fail" else 0

    rows, malformed = _parse_bed(bed)
    qc = assess_footprints(rows, caller=caller, malformed_dropped=malformed)
    _refresh_descriptor(summary, bed, rows, malformed, qc)
    summary["qc"] = qc.as_dict()
    summary_path.write_text(json.dumps(summary, indent=2))
    print(json.dumps(qc.as_dict(), indent=2))
    if args.fail_on_qc and qc.status == "fail":
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

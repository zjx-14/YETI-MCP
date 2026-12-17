#!/usr/bin/env python3
"""Deaminase QC: centre vs flank C→T (G→A) edit rate — not cut-site density.

DddA libraries do not produce enzymatic cuts at fragment ends. The honest
specificity check is whether called footprint centres show the expected editing
pattern versus immediately flanking bases, compared with width-matched random
intervals in the same peaks (same logic as run_postanalysis cut-ratio controls).
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from pseudocutsite_scan import scan_region_edit_signals  # noqa: E402


def _mean_edit_rate(bam, chrom: str, start: int, end: int) -> float | None:
    if end <= start:
        return None
    edit_arr, cov_arr, _ = scan_region_edit_signals(bam, chrom, start, end)
    if len(edit_arr) == 0:
        return None
    rates = []
    for e, c in zip(edit_arr.tolist(), cov_arr.tolist()):
        if c > 0:
            rates.append(e / c)
    if not rates:
        return None
    return float(sum(rates) / len(rates))


def _footprint_centre_flank_rates(
    bam,
    chrom: str,
    start: int,
    end: int,
    *,
    centre_half: int,
    flank_half: int,
) -> tuple[float | None, float | None]:
    """Centre and immediate-flank mean C→T edit fractions.

    Protected footprints (ACCESS / deaminase callers) typically show *lower*
    editing in the centre than in flanking accessible DNA.
    """
    c = (start + end) // 2
    width = max(end - start, 2)
    ch = max(2, min(centre_half, width // 2))
    fh = max(3, flank_half)
    centre_lo, centre_hi = c - ch, c + ch
    left_lo, left_hi = start - fh, start
    right_lo, right_hi = end, end + fh
    centre = _mean_edit_rate(bam, chrom, centre_lo, centre_hi)
    left = _mean_edit_rate(bam, chrom, left_lo, left_hi)
    right = _mean_edit_rate(bam, chrom, right_lo, right_hi)
    flanks = [x for x in (left, right) if x is not None]
    flank = float(sum(flanks) / len(flanks)) if flanks else None
    return centre, flank


def _load_intervals(path: Path, max_sites: int) -> list[tuple[str, int, int]]:
    rows: list[tuple[str, int, int]] = []
    for line in path.read_text(errors="replace").splitlines():
        if not line.strip() or line.startswith(("#", "track", "browser")):
            continue
        f = line.split("\t")
        if len(f) < 3:
            continue
        chrom, a, b = f[0], int(f[1]), int(f[2])
        if b > a:
            rows.append((chrom, a, b))
    if len(rows) > max_sites:
        random.seed(1)
        rows = random.sample(rows, max_sites)
    return rows


def _collect_ratios(bam, intervals: list[tuple[str, int, int]], **kw) -> list[float]:
    out: list[float] = []
    for chrom, start, end in intervals:
        centre, flank = _footprint_centre_flank_rates(bam, chrom, start, end, **kw)
        if centre is None or flank is None or flank <= 0:
            continue
        out.append(centre / flank)
    return out


def _shuffle_control_bed(
    fp_path: Path,
    peaks_path: Path,
    sizes_path: Path,
    out_path: Path,
    max_sites: int,
) -> bool:
    import subprocess

    cmd = [
        "bedtools", "shuffle", "-i", str(fp_path), "-g", str(sizes_path),
        "-incl", str(peaks_path), "-seed", "1", "-noOverlapping",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError:
        return False
    if proc.returncode != 0 or not proc.stdout.strip():
        return False
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()][:max_sites]
    if not lines:
        return False
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bam", required=True)
    p.add_argument("--footprints", required=True)
    p.add_argument("--peaks", default="")
    p.add_argument("--out-json", required=True)
    p.add_argument("--max-sites", type=int, default=5000)
    p.add_argument("--centre-half", type=int, default=5)
    p.add_argument("--flank-half", type=int, default=15)
    p.add_argument("--chrom-sizes", default="", help="for bedtools shuffle control")
    a = p.parse_args()

    import pysam

    fp = Path(a.footprints)
    if not fp.is_file():
        print(f"[deaminase_qc] missing footprints: {fp}", file=sys.stderr)
        return 2
    bam_path = Path(a.bam)
    if not bam_path.is_file():
        print(f"[deaminase_qc] missing BAM: {bam_path}", file=sys.stderr)
        return 2

    intervals = _load_intervals(fp, a.max_sites)
    if not intervals:
        print("[deaminase_qc] no footprint intervals", file=sys.stderr)
        return 2

    kw = {"centre_half": a.centre_half, "flank_half": a.flank_half}
    with pysam.AlignmentFile(str(bam_path), "rb") as bam:
        call_ratios = _collect_ratios(bam, intervals, **kw)

    ctrl_ratios: list[float] = []
    peaks = Path(a.peaks) if a.peaks else None
    sizes = Path(a.chrom_sizes) if a.chrom_sizes else None
    if peaks and peaks.is_file() and sizes and sizes.is_file():
        ctrl_bed = Path(a.out_json).with_name("control_footprints.bed")
        if _shuffle_control_bed(fp, peaks, sizes, ctrl_bed, a.max_sites):
            ctrl_iv = _load_intervals(ctrl_bed, a.max_sites)
            with pysam.AlignmentFile(str(bam_path), "rb") as bam:
                ctrl_ratios = _collect_ratios(bam, ctrl_iv, **kw)

    def med(xs: list[float]) -> float | None:
        return float(statistics.median(xs)) if xs else None

    call_m = med(call_ratios)
    ctrl_m = med(ctrl_ratios)
    vs_ctrl = round(call_m / ctrl_m, 4) if call_m is not None and ctrl_m and ctrl_m > 0 else None

    notes: list[str] = []
    notes.append(
        "Deaminase QC uses centre/flank C→T edit rate from the BAM (MD tag required), "
        "not cut-site density — the DNase/ATAC postanalysis control is assay-mismatched."
    )
    if call_m is None:
        notes.append("Could not compute centre/flank edit ratios on calls (coverage or MD tags).")
    elif ctrl_m is None:
        notes.append(
            f"Calls centre/flank edit ratio median = {call_m:.4f}; no matched peak control "
            "(needs --peaks and chrom sizes) — interpret only with caution."
        )
    else:
        notes.append(
            f"Calls centre/flank edit ratio median = {call_m:.4f}; "
            f"width-matched random in peaks = {ctrl_m:.4f}."
        )
        # Lower centre rate vs flanks => protection; vs control, calls should be more depleted.
        if call_m < ctrl_m * 0.9:
            notes.append(
                "Footprint centres are more editing-depleted than matched random intervals "
                "— consistent with deaminase protection at calls."
            )
        elif call_m > ctrl_m * 1.1:
            notes.append(
                "Footprint centres are LESS editing-depleted than matched random intervals "
                "— calls do not show the expected deaminase protection pattern."
            )
        else:
            notes.append(
                "Centre/flank edit ratios on calls are similar to matched random intervals "
                "— weak support for deaminase footprints."
            )

    payload = {
        "assay_qc": "deaminase_ct_edit_rate",
        "n_calls_profiled": len(call_ratios),
        "n_control_profiled": len(ctrl_ratios),
        "centre_flank_ct_edit_ratio": call_m,
        "control_centre_flank_ct_edit_ratio": ctrl_m,
        "ct_edit_ratio_vs_control": vs_ctrl,
        "notes": notes,
    }
    Path(a.out_json).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    for n in notes:
        print(f"[deaminase_qc] {n}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

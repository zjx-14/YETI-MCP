#!/usr/bin/env python
"""Export ChromBPNet output to the canonical scored BED5 (footprints.bed).

Faithful port of pipelines/chrombpnet_benchmark/chrombpnet_bed.py
(``export_footprint_bed`` + ``_EXPORT_PY`` + ``_EXPORT_H5_PY``), collapsed into one
script that runs INSIDE the chrombpnet image (pyBigWig / h5py / numpy come from it).

Source preference, same order as the pipeline:
  1. marginal-footprint BigWigs under chrombpnet_model/footprint_bw  (pyBigWig)
  2. a *.profile_scores.h5 + its interpreted-regions BED            (projected_shap)
  3. only marginal_footprints_footprints.h5 present -> exit 3, so the caller runs
     `chrombpnet contribs_bw` to produce (2) and calls back.
  4. nothing exportable -> empty BED + warning (matches the pipeline).

Output rows are BED5: chrom, start, end, ".", score — sorted and overlap-merged with
the max score, exactly as the pipeline does.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_MARGINAL_H5_NAME = "marginal_footprints_footprints.h5"
_CONTRIBS_PREFIX = "marginal_footprints_contribs"

NEED_CONTRIBS = 3  # exit code: caller must run `chrombpnet contribs_bw` first


# ---------------------------------------------------------------- path resolution
def footprint_bw_dir(caller_dir: Path) -> Path:
    for rel in ("chrombpnet_model/footprint_bw", "deliverables/footprint_bw"):
        p = caller_dir / rel
        if p.is_dir():
            return p.resolve()
    return caller_dir / "chrombpnet_model" / "footprint_bw"


def list_bigwigs(bw_dir: Path) -> list[Path]:
    if not bw_dir.is_dir():
        return []
    hits = sorted(bw_dir.glob("*.bw")) or sorted(bw_dir.rglob("*.bw"))
    return [p for p in hits if p.is_file()]


def resolve_marginal_footprints_h5(caller_dir: Path):
    for bw_dir in (footprint_bw_dir(caller_dir), caller_dir / "deliverables" / "footprint_bw"):
        if not bw_dir.is_dir():
            continue
        direct = bw_dir / _MARGINAL_H5_NAME
        if direct.is_file():
            return direct.resolve()
        for hit in sorted(bw_dir.glob("*%s" % _MARGINAL_H5_NAME)):
            if hit.is_file():
                return hit.resolve()
    return None


def resolve_profile_scores_h5(caller_dir: Path):
    candidates: list[Path] = []
    bw_dir = footprint_bw_dir(caller_dir)
    for stem in (_CONTRIBS_PREFIX, "marginal_footprints"):
        candidates.append(bw_dir / f"{stem}.profile_scores.h5")

    interp = caller_dir / "chrombpnet_model" / "auxiliary" / "interpret_subsample"
    if interp.is_dir():
        candidates.extend(sorted(interp.glob("*nobias*.profile_scores.h5")))
        candidates.extend(
            h for h in sorted(interp.glob("*.profile_scores.h5")) if "bias" not in h.name.lower()
        )

    deliver_interp = caller_dir / "deliverables" / "interpret_subsample"
    if deliver_interp.is_dir():
        candidates.extend(sorted(deliver_interp.glob("*nobias*.profile_scores.h5")))

    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_file():
            return resolved
    return None


def resolve_regions_bed(caller_dir: Path, scores_h5: Path):
    stem = scores_h5.name.replace(".profile_scores.h5", "")
    for name in (f"{stem}.interpreted_regions.bed", "chrombpnet_nobias.interpreted_regions.bed"):
        candidate = scores_h5.parent / name
        if candidate.is_file():
            return candidate.resolve()
    for rel in (
        "chrombpnet_model/auxiliary/filtered.peaks.bed",
        "chrombpnet_model/auxiliary/30K_subsample_peaks.bed",
    ):
        candidate = caller_dir / rel
        if candidate.is_file():
            return candidate.resolve()
    return None


# ---------------------------------------------------------------------- BED output
def write_merged_bed(rows, out_bed: Path) -> int:
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    merged: list[tuple[str, int, int, float]] = []
    for chrom, start, end, score in rows:
        if merged and merged[-1][0] == chrom and start <= merged[-1][2]:
            prev = merged[-1]
            merged[-1] = (chrom, prev[1], max(prev[2], end), max(prev[3], score))
        else:
            merged.append((chrom, start, end, score))
    out_bed.parent.mkdir(parents=True, exist_ok=True)
    with out_bed.open("w", encoding="utf-8") as fh:
        for chrom, start, end, score in merged:
            fh.write(f"{chrom}\t{start}\t{end}\t.\t{score}\n")
    return len(merged)


# ------------------------------------------------------------------ source 1: BigWig
def export_from_bigwigs(bw_files, out_bed: Path, threshold: float, min_width: int) -> int:
    import pyBigWig

    rows = []
    for bw_path in bw_files:
        bw = pyBigWig.open(str(bw_path))
        if bw is None:
            continue
        try:
            for chrom in bw.chroms():
                intervals = bw.intervals(chrom)
                if not intervals:
                    continue
                for start, end, val in intervals:
                    if float(val) < threshold or end - start < min_width:
                        continue
                    rows.append((chrom, int(start), int(end), float(val)))
        finally:
            bw.close()
    return write_merged_bed(rows, out_bed)


# --------------------------------------------------------- source 2: profile scores
def read_projected_shap(scores_h5: Path):
    import h5py

    try:
        import hdf5plugin  # noqa: F401
    except ImportError:
        pass

    with h5py.File(scores_h5, "r") as inf:
        for key in ("projected_shap/seq", "projected_shap", "shap/seq", "shap"):
            if key in inf:
                return inf[key][:]
        projected = inf.get("projected_shap")
        if isinstance(projected, h5py.Group):
            for sub in ("seq", "0"):
                if sub in projected:
                    return projected[sub][:]
    raise KeyError(f"no projected_shap dataset in {scores_h5}")


def peak_score(projected, outputlen: int) -> float:
    """Max |contribution| over the central outputlen window of one region."""
    import numpy as np

    arr = np.asarray(projected, dtype=np.float32)
    per_pos = np.abs(arr) if arr.ndim == 1 else np.abs(arr).sum(axis=0)
    if per_pos.size == 0:
        return 0.0
    half = max(1, int(outputlen) // 2)
    mid = per_pos.shape[0] // 2
    window = per_pos[max(0, mid - half): min(per_pos.shape[0], mid + half)]
    if window.size == 0:
        return float(np.max(per_pos))
    return float(np.max(window))


def count_bed_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    n = 0
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.strip() and not line.startswith(("#", "track")) and len(line.split("\t")) >= 3:
                n += 1
    return n


def export_from_profile_scores(scores_h5: Path, regions_bed: Path, out_bed: Path,
                               threshold: float, min_width: int, outputlen: int) -> int:
    projected = read_projected_shap(scores_h5)
    if projected.shape[0] == 0:
        return write_merged_bed([], out_bed)

    rows = []
    with regions_bed.open(encoding="utf-8", errors="replace") as fh:
        for idx, line in enumerate(fh):
            if idx >= projected.shape[0]:
                break
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            start, end = int(parts[1]), int(parts[2])
            if end - start < min_width:
                continue
            score = peak_score(projected[idx], outputlen)
            if score < threshold:
                continue
            rows.append((parts[0], start, end, score))

    n_regions = count_bed_lines(regions_bed)
    if projected.shape[0] != n_regions:
        sys.stderr.write(
            f"[chrombpnet-bed] WARNING: profile scores rows ({projected.shape[0]}) != "
            f"regions BED lines ({n_regions}) for {scores_h5} — using min length\n"
        )
    return write_merged_bed(rows, out_bed)


# ------------------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser(description="ChromBPNet output -> scored BED5")
    ap.add_argument("--caller-dir", required=True, help="run dir holding chrombpnet_model/")
    ap.add_argument("--out", required=True, help="output BED (footprints.bed)")
    ap.add_argument("--threshold", type=float, default=0.01)
    ap.add_argument("--min-width", type=int, default=1)
    ap.add_argument("--outputlen", type=int, default=1000)
    args = ap.parse_args()

    caller_dir = Path(args.caller_dir)
    out_bed = Path(args.out)

    bw_dir = footprint_bw_dir(caller_dir)
    bw_files = list_bigwigs(bw_dir)
    if bw_files:
        n = export_from_bigwigs(bw_files, out_bed, args.threshold, args.min_width)
        print(f"[chrombpnet-bed] {n} intervals from {len(bw_files)} BigWig(s) -> {out_bed}")
        return 0

    scores_h5 = resolve_profile_scores_h5(caller_dir)
    if scores_h5 is None:
        if resolve_marginal_footprints_h5(caller_dir) is not None:
            sys.stderr.write(
                f"[chrombpnet-bed] no BigWigs under {bw_dir} and no profile scores; "
                "contribution scores must be computed first\n"
            )
            return NEED_CONTRIBS
        out_bed.parent.mkdir(parents=True, exist_ok=True)
        out_bed.write_text("", encoding="utf-8")
        sys.stderr.write(
            f"[chrombpnet-bed] WARNING: no BigWig or exportable footprint H5 under {bw_dir} "
            "— wrote empty BED\n"
        )
        return 0

    regions_bed = resolve_regions_bed(caller_dir, scores_h5)
    if regions_bed is None:
        sys.stderr.write(
            f"[chrombpnet-bed] profile scores at {scores_h5} but no matching regions BED\n"
        )
        return 1

    n = export_from_profile_scores(scores_h5, regions_bed, out_bed,
                                   args.threshold, args.min_width, args.outputlen)
    print(f"[chrombpnet-bed] {n} intervals from {scores_h5.name} -> {out_bed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

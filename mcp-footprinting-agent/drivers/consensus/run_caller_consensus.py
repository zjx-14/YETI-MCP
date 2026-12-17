#!/usr/bin/env python3
"""Build multi-caller footprint consensus BEDs for evaluate / GWAS downstream."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path

from consensus import IntervalIndex, read_bed
from caller_consensus_engine import chrom_sort_key, compute_footprint_consensus, write_bed_scored


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_intervals(bed_path: Path, universe: IntervalIndex | None) -> dict[str, list[tuple[int, int]]]:
    from caller_consensus_engine import read_bed_intervals

    raw = read_bed_intervals(bed_path, merge_within=False)
    if universe is None:
        return raw
    filtered: dict[str, list[tuple[int, int]]] = {}
    for chrom, ivs in raw.items():
        kept = [(s, e) for s, e in ivs if universe.contains((chrom, s, e))]
        if kept:
            filtered[chrom] = kept
    return filtered


def run(manifest: dict, outdir: Path) -> dict:
    outdir = Path(outdir)
    for name in ("analysis_summary.json", "consensus_footprints.bed"):
        if (outdir / name).exists():
            raise ValueError("Analysis outputs already exist; use a fresh output directory")
    for field in ("sample", "assay", "genome", "runs"):
        if not manifest.get(field):
            raise ValueError(f"Manifest requires {field}")
    params = manifest.get("parameters") or {}
    mode = str(params.get("mode") or "cluster").strip().lower()
    min_methods = int(params.get("min_methods") or 0)
    runs = manifest["runs"]
    if len(runs) < 2:
        raise ValueError("At least two caller runs are required")
    if min_methods < 2:
        min_methods = max(2, (len(runs) + 1) // 2)

    universe: IntervalIndex | None = None
    peaks_path = manifest.get("common_peaks")
    if peaks_path:
        keys = read_bed(peaks_path)
        if not keys:
            raise ValueError("common_peaks is empty")
        universe = IntervalIndex(keys)

    methods: list[str] = []
    per_method: dict[str, dict[str, list[tuple[int, int]]]] = {}
    inputs = []
    for item in runs:
        caller = str(item["caller"]).strip()
        if caller in methods:
            raise ValueError(f"Duplicate caller {caller}")
        for field in ("sample", "assay", "genome"):
            if item.get(field) != manifest[field]:
                raise ValueError(f"{caller}: {field} differs or is missing")
        bed_path = Path(item.get("footprint_bed") or Path(item["run_dir"]) / "footprints.bed")
        rc = bed_path.parent / "job.exitcode"
        exit_code = rc.read_text().strip() if rc.is_file() else None
        if exit_code is not None and exit_code != "0":
            raise ValueError(f"{caller}: input run has a nonzero job.exitcode")
        if not bed_path.is_file():
            raise ValueError(f"{caller}: footprint BED not found: {bed_path}")
        intervals = load_intervals(bed_path, universe)
        methods.append(caller)
        per_method[caller] = intervals
        inputs.append({
            "caller": caller,
            "footprint_bed": str(bed_path),
            "sha256": sha256(bed_path),
            "n_input": sum(len(v) for v in intervals.values()),
            "job_exitcode": int(exit_code) if exit_code is not None else None,
        })

    scored, stats = compute_footprint_consensus(
        per_method, tuple(methods), min_methods=min_methods, mode=mode,
    )
    outdir.mkdir(parents=True, exist_ok=True)
    bed_path = outdir / "consensus_footprints.bed"
    n_written = write_bed_scored(bed_path, scored)
    # Alias for callers that expect footprints.bed in the consensus run dir.
    (outdir / "footprints.bed").write_text(bed_path.read_text())

    rows = []
    for chrom in sorted(scored, key=chrom_sort_key):
        for start, end, support in scored[chrom]:
            rows.append({
                "chrom": chrom,
                "start": start,
                "end": end,
                "support": support,
                "sample": manifest["sample"],
                "assay": manifest["assay"],
                "genome": manifest["genome"],
            })
    tsv_path = outdir / "consensus_footprints.tsv"
    with tsv_path.open("w", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["chrom", "start", "end", "support", "sample", "assay", "genome"],
            delimiter="\t",
        )
        writer.writeheader()
        writer.writerows(rows)

    summary = {
        "ok": True,
        "analysis": "footprint_consensus",
        "sample": manifest["sample"],
        "assay": manifest["assay"],
        "genome": manifest["genome"],
        "eligible_callers": methods,
        "n_convinced": n_written,
        "parameters": {"mode": mode, "min_methods": min_methods, **params},
        "stats": stats,
        "inputs": inputs,
        "outputs": {
            "consensus_footprints_bed": str(bed_path),
            "footprints_bed_alias": str(outdir / "footprints.bed"),
            "details_tsv": str(tsv_path),
        },
    }
    if peaks_path:
        summary["common_peaks_sha256"] = sha256(Path(peaks_path))
    (outdir / "analysis_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--outdir", required=True)
    args = parser.parse_args(argv)
    manifest = json.loads(Path(args.manifest).read_text())
    try:
        summary = run(manifest, Path(args.outdir))
    except (OSError, ValueError, TypeError) as exc:
        print(f"[footprint_consensus] {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""scPrinter PRINT-mode footprint caller (no seq2print, no cache() stall).

Loads a scPrinter printer (built by the encode step, Steps 1-4) and computes multiscale
footprint scores via get_footprint_score, then thresholds them into footprints.bed. This is
the caching-free PRINT path: get_footprint_score runs directly from the insertion profile +
Tn5 bias + dispersion model, so it avoids seq2PRINTDataset.cache() which never completes on
bulk data (upstream scPrinter issue #112).

Usage:
  python3 print_footprint.py --printer <h5ad> --regions <bed> --out-bed <footprints.bed>
      --scprinter-data <cache_dir> [--group-name bulk] [--region-width 800]
      [--modes 10] [--score-min 2.0] [--min-len 10] [--n-jobs 16] [--save-key pfs]
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import numpy as np


def _deduplicate_parsed_regions(regions, identifiers: list[str]):
    """Keep the first row for every HDF5-safe scPrinter region identifier."""
    if len(regions) != len(identifiers):
        raise ValueError(
            f"region/identifier length mismatch: {len(regions)} != {len(identifiers)}"
        )
    keep: list[bool] = []
    seen: set[str] = set()
    for identifier in identifiers:
        unique = identifier not in seen
        keep.append(unique)
        seen.add(identifier)
    return regions.loc[keep].copy().reset_index(drop=True)


def _prepare_unique_regions(scp, printer, regions_path: str, region_width: int):
    """Parse and resize regions once, then remove duplicate HDF5 dataset keys.

    scPrinter writes each footprint track to ``obsm/<region identifier>``. Its
    asynchronous writer silently stops a batch when two input regions produce
    the same identifier, while the parent call still exits successfully. Use
    scPrinter's own parser so deduplication exactly follows its resize rules.
    """
    tool_globals = scp.tl.get_footprint_score.__globals__
    regionparser = tool_globals["regionparser"]
    df2regionidentifier = tool_globals["df2regionidentifier"]
    parsed = regionparser(regions_path, printer, region_width)
    if "region_name" in parsed:
        identifiers = [str(value) for value in parsed["region_name"]]
    else:
        identifiers = [str(value) for value in df2regionidentifier(parsed)]
    unique = _deduplicate_parsed_regions(parsed, identifiers)
    return unique, len(parsed), len(parsed) - len(unique)


def _parse_region_key(key: str) -> tuple[str, int, int]:
    # "chr15:92882060-92882860"
    chrom, rest = key.split(":")
    start, end = rest.split("-")
    return chrom, int(start), int(end)


def _call_footprints_from_track(track: np.ndarray, chrom: str, region_start: int,
                                score_min: float, min_len: int) -> list[tuple[str, int, int, float]]:
    """Contiguous stretches of per-base score >= score_min become footprint intervals."""
    out: list[tuple[str, int, int, float]] = []
    above = track >= score_min
    i = 0
    n = len(track)
    while i < n:
        if not above[i]:
            i += 1
            continue
        j = i
        while j < n and above[j]:
            j += 1
        if j - i >= min_len:
            seg = track[i:j]
            out.append((chrom, region_start + i, region_start + j, float(np.nanmax(seg))))
        i = j
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--printer", required=True)
    ap.add_argument("--regions", required=True)
    ap.add_argument("--out-bed", required=True)
    ap.add_argument("--scprinter-data", required=True, help="offline cache dir -> SCPRINTER_DATA")
    ap.add_argument("--group-name", default="bulk")
    ap.add_argument("--region-width", type=int, default=800)
    ap.add_argument("--modes", default="10", help="comma ints = footprint scales (radii bp); default 10 = ~20bp TF scale")
    ap.add_argument("--score-min", type=float, default=2.0, help="per-base footprint score cutoff (-log10 p; >=2 => p<=0.01)")
    ap.add_argument("--min-len", type=int, default=10, help="min footprint length (bp)")
    ap.add_argument("--n-jobs", type=int, default=16)
    ap.add_argument("--save-key", default="pfs")
    ap.add_argument("--genome", default="hg38")
    args = ap.parse_args()

    os.environ.setdefault("SCPRINTER_DATA", args.scprinter_data)
    os.environ["POOCH_ALLOW_UPDATES"] = "0"

    import scprinter as scp

    print(f"[print] scprinter {getattr(scp,'__version__','?')}; loading printer", flush=True)
    genome = getattr(scp.genome, args.genome)
    t0 = time.time()
    printer = scp.load_printer(args.printer, genome)
    barcodes = list(printer.insertion_file.obs_names)
    print(f"[print] printer loaded in {time.time()-t0:.0f}s; {len(barcodes)} group(s)", flush=True)

    regions, input_region_count, duplicate_region_count = _prepare_unique_regions(
        scp,
        printer,
        args.regions,
        args.region_width,
    )
    expected_region_count = len(regions)
    if expected_region_count == 0:
        raise RuntimeError(f"no usable PRINT regions after parsing {args.regions}")
    print(
        f"[print] regions: input={input_region_count}; unique_after_resize="
        f"{expected_region_count}; duplicates_removed={duplicate_region_count}",
        flush=True,
    )

    modes = (np.array([int(x) for x in args.modes.split(",") if x.strip()])
             if args.modes.strip() else np.array([10]))

    t1 = time.time()
    scp.tl.get_footprint_score(
        printer,
        cell_grouping=[barcodes],
        group_names=[args.group_name],
        regions=regions,
        # ``regions`` was already resized by scPrinter's own parser above.
        region_width=None,
        modes=modes,
        save_key=args.save_key,
        n_jobs=args.n_jobs,
        overwrite=True,
    )
    ad = printer.footprintsadata[args.save_key]
    region_keys = list(ad.obsm.keys())
    print(f"[print] get_footprint_score done in {time.time()-t1:.0f}s; {len(region_keys)} regions scored", flush=True)
    if len(region_keys) != expected_region_count:
        raise RuntimeError(
            "incomplete PRINT footprint score object: "
            f"expected {expected_region_count} region tracks, found {len(region_keys)}"
        )

    # Each obsm[region] is (1 group, n_scales, width). Default is a single TF-scale footprint
    # (mode 10 ~ 20bp), so max-over-scales just yields that scale's per-base track. Nucleosome-
    # size scales are deliberately excluded: mixing them + max-over-scales inflates coverage
    # (single TF scale -> ~5.5% region coverage / HINT-like; modes 2,10,20 -> ~45%). Then threshold.
    rows: list[tuple[str, int, int, float]] = []
    for key in region_keys:
        arr = np.asarray(ad.obsm[key])          # (1, n_scales, width)
        if arr.ndim != 3:
            continue
        track = np.nanmax(arr[0], axis=0)        # (width,)
        chrom, r_start, r_end = _parse_region_key(key)
        # region_width may differ from the bed region span; anchor the track at r_start
        rows.extend(_call_footprints_from_track(track, chrom, r_start, args.score_min, args.min_len))

    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    out = Path(args.out_bed)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w") as fh:
        for chrom, s, e, sc in rows:
            fh.write(f"{chrom}\t{s}\t{e}\t.\t{sc:.6g}\t.\n")
    print(f"[print] wrote {len(rows)} footprints -> {out} (score_min={args.score_min})", flush=True)
    if not rows:
        print("[print] WARNING: 0 footprints — check score_min / score scale", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

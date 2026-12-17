#!/usr/bin/env python3
"""Aggregate 10x-style fragments.tsv.gz into pseudo-bulk BED(s).

Dedicated MCP port of the aggregation core in utils/scatac_pseudobulk.py
(library / merge-all / by-celltype). No h5ad / Slurm / apptainer scaffolding —
barcode inputs are plain TSV caches the caller prepares ahead of time.

Modes
-----
merge-all     every fragment row → one pseudo_bulk.bed
library       keep barcodes listed in --barcodes → one pseudo_bulk.bed
by-celltype   --barcode-map (barcode\\tcell_type) → <slug>/pseudo_bulk.bed each
              --cell-types limits that map; omitted or "all" keeps every
              type that passes --min-cells
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path


def log(msg: str) -> None:
    sys.stderr.write(f"[scatac_pseudobulk] {msg}\n")


def normalize_barcode(bc: str) -> str:
    return bc.split("-")[0] if bc else bc


def celltype_slug(cell_type: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", cell_type.strip())
    return s.strip("_") or "celltype"


def _open_text(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def load_whitelist(path: Path) -> set[str]:
    out: set[str] = set()
    with _open_text(path) as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            bc = s.split("\t")[0].strip()
            if not bc:
                continue
            out.add(bc)
            out.add(normalize_barcode(bc))
    return out


def load_barcode_map(path: Path) -> dict[str, str]:
    """Map exact and 10x-suffix-stripped barcodes to one cell type.

    ``AAAA`` and ``AAAA-1`` are the same barcode. A second assignment to a
    different cell type is an error. The same assignment is kept once.
    """
    mapping: dict[str, str] = {}
    for bc, ct in _barcode_map_rows(path):
        _assign_barcode(mapping, bc, ct)
    return mapping


def _barcode_map_rows(path: Path):
    with _open_text(path) as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            if len(parts) < 2:
                raise SystemExit(f"barcode map row needs barcode and cell type: {s}")
            bc, ct = parts[0].strip(), parts[1].strip()
            if not bc or not ct:
                raise SystemExit(f"barcode map row has an empty barcode or cell type: {s}")
            yield bc, ct


def _assign_barcode(mapping: dict[str, str], barcode: str, cell_type: str) -> None:
    if not str(barcode).strip() or not str(cell_type).strip():
        raise SystemExit("barcode map contains an empty barcode or cell type")
    norm = normalize_barcode(barcode)
    for key in (barcode, norm):
        current = mapping.get(key)
        if current is not None and current != cell_type:
            raise SystemExit(
                f"barcode {key} is assigned to both {current} and {cell_type}"
            )
    mapping[barcode] = cell_type
    mapping[norm] = cell_type


def unique_cell_counts(mapping: dict[str, str]) -> Counter[str]:
    """One cell per normalized barcode. Alias keys are not extra cells."""
    by_norm: dict[str, str] = {}
    for barcode, cell_type in mapping.items():
        if not str(barcode).strip() or not str(cell_type).strip():
            raise SystemExit("barcode map contains an empty barcode or cell type")
        norm = normalize_barcode(barcode)
        current = by_norm.get(norm)
        if current is not None and current != cell_type:
            raise SystemExit(
                f"barcode {norm} is assigned to both {current} and {cell_type}"
            )
        by_norm[norm] = cell_type
    return Counter(by_norm.values())


def classify_fragment(parts: list[str]) -> tuple[str, tuple[str, str, str, str] | None]:
    """Classify one fragments.tsv row.

    A kept row is one fragment. Column 5, when present, is the read support
    count and is not added to the fragment total. ``AAAA`` matches ``AAAA-1``
    only through ``normalize_barcode``; no other rewriting is applied.
    """
    if not parts or parts[0].lower() in {"chrom", "chromosome", "#chrom"}:
        return "header", None
    if len(parts) < 4 or not parts[3].strip() or parts[3].strip() == ".":
        return "malformed", None
    try:
        start = int(parts[1])
        end = int(parts[2])
    except ValueError:
        return "malformed", None
    if start < 0 or end <= start:
        return "invalid_interval", None
    return "kept", (parts[0], str(start), str(end), parts[3].strip())


def _take_fragment(parts: list[str], drops: Counter[str]) -> tuple[str, str, str, str] | None:
    status, parsed = classify_fragment(parts)
    if status != "kept" or parsed is None:
        drops[status] += 1
        return None
    return parsed


def _write_merged_bed(raw_path: Path, bed_path: Path) -> int:
    counter: Counter[tuple[str, int, int]] = Counter()
    with raw_path.open(encoding="utf-8") as fh:
        for line in fh:
            p = line.rstrip("\n").split("\t")
            if len(p) < 3:
                continue
            if p[0].lower() in {"chrom", "chromosome", "#chrom"}:
                continue
            try:
                start = int(p[1])
                end = int(p[2])
            except ValueError:
                continue
            if end <= start:
                continue
            counter[(p[0], start, end)] += 1
    with bed_path.open("w", encoding="utf-8") as bed:
        for (chrom, start, end), count in sorted(counter.items()):
            bed.write(f"{chrom}\t{start}\t{end}\t{count}\n")
    return len(counter)


def aggregate_merge_all(
    fragments: Path, out_dir: Path, *, max_lines: int | None
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    raw = out_dir / "_raw_all.frag.tsv"
    n_lines = n_mapped = 0
    drops: Counter[str] = Counter()
    barcodes: set[str] = set()
    with raw.open("w", encoding="utf-8") as fout, _open_text(fragments) as fin:
        for line in fin:
            if line.startswith("#") or not line.strip():
                drops["blank_or_comment"] += 1
                continue
            n_lines += 1
            if max_lines is not None and n_lines > max_lines:
                drops["truncated"] += 1
                break
            parsed = _take_fragment(line.rstrip("\n").split("\t"), drops)
            if parsed is None:
                continue
            chrom, start, end, barcode = parsed
            n_mapped += 1
            barcodes.add(normalize_barcode(barcode))
            fout.write(f"{chrom}\t{start}\t{end}\t{barcode}\n")
    if n_mapped == 0:
        raise SystemExit("No fragments kept in merge-all mode")
    bed = out_dir / "pseudo_bulk.bed"
    n_intervals = _write_merged_bed(raw, bed)
    return {
        "mode": "merge-all",
        "beds": {"library": str(bed)},
        "raw_fragments": {"library": str(raw)},
        "n_frags": n_mapped,
        "n_intervals": n_intervals,
        "n_unique_barcodes": len(barcodes),
        "n_dropped": dict(drops),
    }


def aggregate_library(
    fragments: Path, whitelist: set[str], out_dir: Path, *, max_lines: int | None
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    raw = out_dir / "_raw_library.frag.tsv"
    n_lines = n_mapped = n_unmatched = 0
    drops: Counter[str] = Counter()
    with raw.open("w", encoding="utf-8") as fout, _open_text(fragments) as fin:
        for line in fin:
            if line.startswith("#") or not line.strip():
                drops["blank_or_comment"] += 1
                continue
            n_lines += 1
            if max_lines is not None and n_lines > max_lines:
                drops["truncated"] += 1
                break
            parsed = _take_fragment(line.rstrip("\n").split("\t"), drops)
            if parsed is None:
                continue
            chrom, start, end, barcode = parsed
            if barcode not in whitelist and normalize_barcode(barcode) not in whitelist:
                n_unmatched += 1
                continue
            n_mapped += 1
            fout.write(f"{chrom}\t{start}\t{end}\t{barcode}\n")
    if n_mapped == 0:
        raise SystemExit("No fragments mapped to barcode whitelist")
    bed = out_dir / "pseudo_bulk.bed"
    n_intervals = _write_merged_bed(raw, bed)
    return {
        "mode": "library",
        "beds": {"library": str(bed)},
        "raw_fragments": {"library": str(raw)},
        "n_frags": n_mapped,
        "n_intervals": n_intervals,
        "n_cells": len({normalize_barcode(barcode) for barcode in whitelist}),
        "n_unmatched": n_unmatched,
        "n_dropped": dict(drops),
    }


def requested_cell_types(cell_types: list[str] | None) -> list[str] | None:
    """Named types to keep. None means every type that passes min_cells.

    ``all`` is that unfiltered choice. A name that is not requested is not written.
    """
    if not cell_types:
        return None
    names: list[str] = []
    for item in cell_types:
        text = str(item).strip()
        if text and text not in names:
            names.append(text)
    if not names or names == ["all"]:
        return None
    if "all" in names:
        raise SystemExit("cell_types 'all' cannot be combined with named cell types")
    return names


def aggregate_by_celltype(
    fragments: Path,
    mapping: dict[str, str],
    out_dir: Path,
    *,
    min_cells: int,
    max_lines: int | None,
    cell_types: list[str] | None = None,
) -> dict:
    raw_dir = out_dir / "_raw_fragments"
    raw_dir.mkdir(parents=True, exist_ok=True)
    ct_counts = unique_cell_counts(mapping)
    requested = requested_cell_types(cell_types)
    if requested is None:
        allowed = {ct for ct, n in ct_counts.items() if n >= min_cells}
        if not allowed:
            raise SystemExit(f"No cell types with >= {min_cells} barcodes")
    else:
        unknown = [ct for ct in requested if ct not in ct_counts]
        short = [ct for ct in requested if ct in ct_counts and ct_counts[ct] < min_cells]
        if unknown:
            raise SystemExit("cell types not in barcode map: " + ", ".join(unknown))
        if short:
            raise SystemExit(
                f"cell types below min_cells {min_cells}: " + ", ".join(short)
            )
        allowed = set(requested)

    handles: dict[str, object] = {}
    slug_to_ct: dict[str, str] = {}
    slug_frags: dict[str, int] = defaultdict(int)
    n_lines = n_mapped = n_unmatched = n_outside = 0
    drops: Counter[str] = Counter()
    try:
        with _open_text(fragments) as fin:
            for line in fin:
                if line.startswith("#") or not line.strip():
                    drops["blank_or_comment"] += 1
                    continue
                n_lines += 1
                if max_lines is not None and n_lines > max_lines:
                    drops["truncated"] += 1
                    break
                parsed = _take_fragment(line.rstrip("\n").split("\t"), drops)
                if parsed is None:
                    continue
                chrom, start, end, barcode = parsed
                ct = mapping.get(barcode) or mapping.get(normalize_barcode(barcode))
                if ct is None:
                    n_unmatched += 1
                    continue
                if ct not in allowed:
                    n_outside += 1
                    continue
                n_mapped += 1
                slug = celltype_slug(ct)
                if slug not in handles:
                    slug_to_ct[slug] = ct
                    handles[slug] = (raw_dir / f"{slug}.frag.tsv").open(
                        "w", encoding="utf-8"
                    )
                handles[slug].write(f"{chrom}\t{start}\t{end}\t{barcode}\n")  # type: ignore[attr-defined]
                slug_frags[slug] += 1
    finally:
        for h in handles.values():
            h.close()  # type: ignore[union-attr]

    if n_mapped == 0:
        raise SystemExit("No fragments mapped to barcode→cell-type map")

    beds: dict[str, str] = {}
    raw_frags: dict[str, str] = {}
    for slug, ct in slug_to_ct.items():
        slug_dir = out_dir / slug
        slug_dir.mkdir(parents=True, exist_ok=True)
        raw_path = raw_dir / f"{slug}.frag.tsv"
        bed = slug_dir / "pseudo_bulk.bed"
        _write_merged_bed(raw_path, bed)
        beds[slug] = str(bed)
        raw_frags[slug] = str(raw_path)

    return {
        "mode": "by-celltype",
        "beds": beds,
        "raw_fragments": raw_frags,
        "slug_to_celltype": slug_to_ct,
        "slug_frags": dict(slug_frags),
        "n_frags": n_mapped,
        "n_unmatched": n_unmatched,
        "n_outside_requested_type": n_outside,
        "n_dropped": dict(drops),
        "cell_counts": dict(ct_counts),
        "min_cells": min_cells,
        "cell_types": requested if requested is not None else ["all"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=("merge-all", "library", "by-celltype"), required=True)
    ap.add_argument("--fragments", type=Path, required=True)
    ap.add_argument("--outdir", type=Path, required=True)
    ap.add_argument("--barcodes", type=Path, default=None,
                    help="barcode whitelist (library mode)")
    ap.add_argument("--barcode-map", type=Path, default=None,
                    help="barcode\\tcell_type TSV (by-celltype mode)")
    ap.add_argument("--min-cells", type=int, default=50)
    ap.add_argument("--max-fragment-lines", type=int, default=None)
    ap.add_argument(
        "--cell-types",
        default=None,
        help="comma-separated cell types; 'all' or omitted keeps every type passing min_cells",
    )
    args = ap.parse_args()

    fragments = args.fragments.expanduser().resolve()
    out_dir = args.outdir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if not fragments.is_file():
        log(f"fragments not found: {fragments}")
        return 2

    max_lines = args.max_fragment_lines
    if args.mode == "merge-all":
        payload = aggregate_merge_all(fragments, out_dir, max_lines=max_lines)
    elif args.mode == "library":
        if args.barcodes is None:
            log("--barcodes required for library mode")
            return 2
        wl = load_whitelist(args.barcodes.expanduser().resolve())
        if not wl:
            log("empty barcode whitelist")
            return 2
        payload = aggregate_library(fragments, wl, out_dir, max_lines=max_lines)
    else:
        if args.barcode_map is None:
            log("--barcode-map required for by-celltype mode")
            return 2
        mapping = load_barcode_map(args.barcode_map.expanduser().resolve())
        if not mapping:
            log("empty barcode map")
            return 2
        selected = None
        if args.cell_types:
            selected = [part.strip() for part in args.cell_types.split(",") if part.strip()]
        payload = aggregate_by_celltype(
            fragments,
            mapping,
            out_dir,
            min_cells=args.min_cells,
            max_lines=max_lines,
            cell_types=selected,
        )

    summary = out_dir / "aggregate_summary.json"
    summary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    log(f"wrote {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

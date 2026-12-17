#!/usr/bin/env python3
"""Slice chr19 fragment rows for the single-cell demos.

This is a developer step. setup_demo.sh does not run it and does not download
these files. Pass the original fragment files; the script keeps chr19 and, for
BMMC, the three demo cell types. It does not build a BAM. The demo runner
aggregates those fragments through the MCP server.
"""

from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path

from singlecell_spec import (
    BMMC_CELL_CLASS,
    BMMC_CELL_TYPES,
    CHROM,
    CHROM_LENGTH,
    DATASETS,
    PRE_SHIFTED,
    REFERENCE_VERSION,
)

ROOT = Path(__file__).resolve().parents[1]


def fail(message: str) -> None:
    raise SystemExit(f"ERROR: {message}")


def open_text(path: Path):
    if path.suffix == ".gz" or path.name.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def subset_fragments(source: Path, dest: Path, chrom: str = CHROM) -> dict[str, int]:
    """Keep fragment rows on one chromosome. Returns row and barcode counts."""
    if not source.is_file():
        fail(f"missing fragments: {source}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    barcodes: set[str] = set()
    kept = 0
    with open_text(source) as src, gzip.open(dest, "wt", encoding="utf-8") as out:
        for line in src:
            if not line.strip() or line.startswith("#"):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 4 or fields[0] != chrom:
                continue
            out.write("\t".join(fields) + "\n")
            barcodes.add(fields[3])
            kept += 1
    if kept == 0:
        fail(f"no {chrom} fragment rows in {source}")
    return {"n_fragments": kept, "n_barcodes": len(barcodes)}


def subset_barcode_map(
    source: Path,
    dest: Path,
    cell_types: tuple[str, ...] = BMMC_CELL_TYPES,
) -> dict[str, int]:
    """Keep barcode\\tcell_type rows for the demo cell types."""
    if not source.is_file():
        fail(f"missing barcode map: {source}")
    wanted = set(cell_types)
    counts = {name: 0 for name in cell_types}
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open_text(source) as src, dest.open("w", encoding="utf-8") as out:
        for line in src:
            if not line.strip() or line.startswith("#"):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 2:
                continue
            if fields[0].lower() in {"barcode", "barcodes"}:
                continue
            cell = fields[1].strip()
            if cell not in wanted:
                continue
            out.write(f"{fields[0].strip()}\t{cell}\n")
            counts[cell] += 1
    missing = [name for name, count in counts.items() if count == 0]
    if missing:
        fail("barcode map has no rows for: " + ", ".join(missing))
    return counts


def write_cell_class(dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    lines = ["cell_type\tclass"]
    for name in BMMC_CELL_TYPES:
        lines.append(f"{name}\t{BMMC_CELL_CLASS[name]}")
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_manifest(path: Path, body: dict) -> None:
    path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")


def base_manifest(kind: str, counts: dict) -> dict:
    spec = DATASETS[kind]
    return {
        "dataset": kind,
        "label": spec["label"],
        "assay": spec["assay"],
        "assembly": "GRCh38",
        "region": {
            "chrom": CHROM,
            "start_0based": 0,
            "end_0based": CHROM_LENGTH,
        },
        "reference": f"yeti-mini-reference-{REFERENCE_VERSION}",
        "pre_shifted": PRE_SHIFTED,
        "cell_line": spec["cell_line"],
        "source": spec["source"],
        "n_fragments": counts["n_fragments"],
        "n_barcodes": counts["n_barcodes"],
        "derived": "chr19 rows copied from the original fragment file. BAM and peaks are made by the demo runner.",
    }


def build_scatac(fragments: Path, barcodes: Path | None, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    counts = subset_fragments(fragments, dest_dir / "fragments.tsv.gz")
    seen = _barcodes_in_fragments(dest_dir / "fragments.tsv.gz")
    if barcodes is not None:
        allowed = {
            line.strip().split("\t")[0]
            for line in open_text(barcodes)
            if line.strip() and not line.startswith("#")
            and line.split("\t")[0].lower() not in {"barcode", "barcodes"}
        }
        seen &= allowed
        if not seen:
            fail("barcode whitelist has no barcode that also appears on chr19")
    (dest_dir / "barcodes.txt").write_text(
        "".join(f"{item}\n" for item in sorted(seen)),
        encoding="utf-8",
    )
    counts["n_barcodes"] = len(seen)
    body = base_manifest("scatac", counts)
    body["fragments"] = "fragments.tsv.gz"
    body["barcodes"] = "barcodes.txt"
    body["mode"] = "library"
    write_manifest(dest_dir / "manifest.json", body)
    print(f"scATAC chr19 fragments: {counts['n_fragments']} rows, {counts['n_barcodes']} barcodes")


def build_bmmc(fragments: Path, barcode_map: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    counts_by_type = subset_barcode_map(barcode_map, dest_dir / "barcode_map.tsv")
    barcode_cell: dict[str, str] = {}
    with (dest_dir / "barcode_map.tsv").open(encoding="utf-8") as handle:
        for line in handle:
            barcode, cell = line.rstrip("\n").split("\t", 1)
            barcode_cell[barcode] = cell
    dest = dest_dir / "fragments.tsv.gz"
    kept = 0
    used: set[str] = set()
    fragments_by_type = {name: 0 for name in BMMC_CELL_TYPES}
    with open_text(fragments) as src, gzip.open(dest, "wt", encoding="utf-8") as out:
        for line in src:
            if not line.strip() or line.startswith("#"):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 4 or fields[0] != CHROM or fields[3] not in barcode_cell:
                continue
            out.write("\t".join(fields) + "\n")
            used.add(fields[3])
            fragments_by_type[barcode_cell[fields[3]]] += 1
            kept += 1
    empty = [name for name, count in fragments_by_type.items() if count == 0]
    if empty:
        fail(f"no {CHROM} fragments for: " + ", ".join(empty))
    write_cell_class(dest_dir / "cell_class.tsv")
    body = base_manifest("bmmc", {"n_fragments": kept, "n_barcodes": len(used)})
    body["fragments"] = "fragments.tsv.gz"
    body["barcode_map"] = "barcode_map.tsv"
    body["cell_class"] = "cell_class.tsv"
    body["mode"] = "by-celltype"
    body["cell_types"] = list(BMMC_CELL_TYPES)
    body["cell_type_barcodes_in_map"] = counts_by_type
    body["cell_type_fragments"] = fragments_by_type
    body["min_cells"] = 1
    body["min_cells_note"] = (
        "The runner uses this value. It is 1 so a chr19 slice is not dropped "
        "for having fewer than the published 50-cell default."
    )
    write_manifest(dest_dir / "manifest.json", body)
    print(
        f"BMMC chr19 fragments: {kept} rows, {len(used)} barcodes, "
        f"map counts {counts_by_type}"
    )


def _barcodes_in_fragments(path: Path) -> set[str]:
    found: set[str] = set()
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            fields = line.rstrip("\n").split("\t")
            if len(fields) >= 4:
                found.add(fields[3])
    return found


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scatac-fragments", type=Path)
    parser.add_argument("--scatac-barcodes", type=Path)
    parser.add_argument("--bmmc-fragments", type=Path)
    parser.add_argument("--bmmc-barcode-map", type=Path)
    args = parser.parse_args()
    if args.scatac_fragments is None and args.bmmc_fragments is None:
        fail("pass --scatac-fragments and/or --bmmc-fragments")
    if args.scatac_fragments is not None:
        build_scatac(args.scatac_fragments, args.scatac_barcodes, ROOT / "data" / "scatac")
    if args.bmmc_fragments is not None:
        if args.bmmc_barcode_map is None:
            fail("--bmmc-barcode-map is required with --bmmc-fragments")
        build_bmmc(args.bmmc_fragments, args.bmmc_barcode_map, ROOT / "data" / "bmmc")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Extra annotation groupings for footprints, comparison, and enrichment.

Cell type is the default group. Every other column that is not a row key is
listed for the user. The user decides whether to group by one of those columns.
After the user confirms a column, a derived table puts that label in the
cell-type slot so the existing pseudo-bulk, summary, and LDSC / g-chromVAR
tools can run on those groups.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

_IDENTITY = {
    "barcode", "barcodes", "cb", "cell_barcode", "cell_id", "nucleus",
    "nucleus_id", "sample", "sample_id", "library", "library_id", "umi",
    "read", "readname",
}
_CELLTYPE = {"celltype", "cell_type", "celltype_label", "cluster", "seurat_clusters"}


def inspect_annotation_groups(path: str | Path) -> dict[str, Any]:
    """List annotation columns. Row keys are separate from columns the user may choose."""
    source = Path(path).expanduser()
    if not source.is_file():
        raise ValueError(f"annotation table not found: {source}")
    header, counts, n_rows = _column_values(source)
    if not header:
        raise ValueError(f"annotation table has no header: {source}")
    fields = [_norm(name) for name in header]
    extras: list[dict[str, Any]] = []
    row_keys: list[str] = []
    default_group = ""
    for index, name in enumerate(fields):
        values = counts[index]
        if name in _IDENTITY:
            row_keys.append(header[index])
            continue
        record = {
            "column": header[index],
            "n_levels": len(values),
            "levels": sorted(values),
        }
        if name in _CELLTYPE and not default_group:
            default_group = header[index]
            continue
        extras.append(record)
    return {
        "ann_table": str(source),
        "n_rows": n_rows,
        "default_group": default_group,
        "extra_groups": extras,
        "row_keys": row_keys,
    }


def write_group_annotation(
    path: str | Path,
    group_column: str,
    dest: str | Path,
) -> dict[str, str]:
    """Write ``sample, barcode, celltype`` using ``group_column`` as the label.

    Also write ``barcode, cell_type`` for the fragments pseudo-bulk map.
    """
    source = Path(path).expanduser()
    header, _rows = _sample_rows(source, 1)
    fields = [_norm(name) for name in header]
    try:
        group_at = fields.index(_norm(group_column))
    except ValueError as exc:
        raise ValueError(f"{source} has no column {group_column}") from exc
    sample_at = next((i for i, name in enumerate(fields) if name in {"sample", "sample_id"}), None)
    barcode_at = next((i for i, name in enumerate(fields) if name in {"barcode", "barcodes", "cb", "cell_barcode"}), None)
    if barcode_at is None:
        raise ValueError(f"{source} has no barcode column")
    out = Path(dest).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    barcode_map = out.with_suffix(".barcode_map.tsv")
    seen: set[str] = set()
    n = 0
    with _open_text(source) as src, out.open("w", encoding="utf-8") as ann, barcode_map.open("w", encoding="utf-8") as bmap:
        ann.write("sample\tbarcode\tcelltype\n")
        bmap.write("barcode\tcell_type\n")
        reader = csv.reader(src, delimiter=_delimiter(source))
        first = True
        for parts in reader:
            if first:
                first = False
                if parts and _norm(parts[0]) in {"sample", "barcode", "barcodes"}:
                    continue
            if group_at >= len(parts) or barcode_at >= len(parts):
                continue
            barcode = parts[barcode_at].strip()
            label = parts[group_at].strip()
            if not barcode or not label:
                continue
            sample = parts[sample_at].strip() if sample_at is not None and sample_at < len(parts) else "all"
            if not sample:
                sample = "all"
            ann.write(f"{sample}\t{barcode}\t{label}\n")
            if barcode not in seen:
                seen.add(barcode)
                bmap.write(f"{barcode}\t{label}\n")
            n += 1
    if n == 0:
        raise ValueError(f"no rows with a barcode and {group_column} in {source}")
    return {"ann_table": str(out), "barcode_map": str(barcode_map), "n_rows": str(n)}


def next_extra_id(table_b: list[dict[str, Any]] | None) -> str:
    nums = []
    for row in table_b or []:
        label = str(row.get("e") or "")
        if label.startswith("E") and label[1:].isdigit():
            nums.append(int(label[1:]))
    return f"E{max(nums, default=0) + 1}"


def upsert_extra(table_b: list[dict[str, Any]] | None, row: dict[str, str]) -> list[dict[str, str]]:
    """Replace a previous annotation-grouping question; keep its E number."""
    previous = [item for item in (table_b or []) if isinstance(item, dict)]
    same = next((item for item in previous if item.get("topic") == row["topic"]), None)
    if same and same.get("e"):
        row = {**row, "e": str(same["e"])}
    kept = [item for item in previous if item.get("topic") != row["topic"]]
    kept.append(row)
    return [{str(k): str(v) for k, v in item.items()} for item in kept]


def _column_values(path: Path) -> tuple[list[str], list[set[str]], int]:
    counts: list[set[str]] = []
    header: list[str] = []
    n_rows = 0
    with _open_text(path) as handle:
        reader = csv.reader(handle, delimiter=_delimiter(path))
        for parts in reader:
            if not parts or not any(part.strip() for part in parts):
                continue
            if parts[0].startswith("#"):
                continue
            if not header:
                header = [part.strip() for part in parts]
                counts = [set() for _ in header]
                continue
            n_rows += 1
            for index, part in enumerate(parts):
                if index >= len(counts):
                    break
                text = part.strip()
                if text:
                    counts[index].add(text)
    return header, counts, n_rows


def _sample_rows(path: Path, limit: int) -> tuple[list[str], list[list[str]]]:
    delimiter = _delimiter(path)
    rows: list[list[str]] = []
    header: list[str] = []
    with _open_text(path) as handle:
        reader = csv.reader(handle, delimiter=delimiter)
        for parts in reader:
            if not parts or not any(part.strip() for part in parts):
                continue
            if parts[0].startswith("#"):
                continue
            if not header:
                header = [part.strip() for part in parts]
                continue
            rows.append([part.strip() for part in parts])
            if len(rows) >= limit:
                break
    return header, rows


def _delimiter(path: Path) -> str:
    with _open_text(path) as handle:
        line = handle.readline()
    return "\t" if "\t" in line else ","


def _open_text(path: Path):
    if str(path).endswith(".gz"):
        import gzip
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def _norm(name: str) -> str:
    return name.strip().lower().replace(" ", "_")

"""Library profile for recommendation. Counts are never invented.

ATAC-seq and DNase-seq benchmark depths are published read totals.
A fragment file is counted as fragments and is not converted into reads.
A paired-end BAM index counts alignment records, two per fragment, and is
not treated as a fragment count. scATAC cell quantiles come only from the
barcode column of a fragment file.
"""

from __future__ import annotations

import gzip
from pathlib import Path
from typing import Any

from .job_resources import library_counts_from_alignment
from .registry import normalize_assay

_COUNT_FIELDS = ("n_reads", "n_fragments", "n_barcodes")


def _count_state(value: Any) -> tuple[str, float | None]:
    """Classify a count. Zero is a real measurement; only absence is missing."""
    if value is None or value == "":
        return "missing", None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "invalid", None
    number = float(value)
    if number < 0:
        return "invalid", None
    return "present", number


def _positive(value: Any) -> float | None:
    state, number = _count_state(value)
    if state != "present" or number is None or number <= 0:
        return None
    return number


def _quantile(values: list[int], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    weight = pos - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def profile_fragment_file(
    path: str | Path,
    *,
    allowlist: list[str] | None = None,
) -> dict[str, Any]:
    """Count a fragment TSV. Zero-fragment cells are absent unless an allowlist names them.

    A valid row has chrom, start, end, with end greater than start.
    Column 4 is the barcode when present. Exact duplicate lines are counted
    separately and still included in the fragment total. Quantiles use cells
    with at least one valid fragment, plus allowlisted cells at zero.
    """
    file_path = Path(path)
    result: dict[str, Any] = {
        "path": str(file_path),
        "input_type": "fragments",
        "counting_method": "fragment_tsv_rows",
        "ok": False,
    }
    if not file_path.is_file():
        result["note"] = "fragment file is missing"
        return result
    opener = gzip.open if str(file_path).endswith(".gz") else open
    per_cell: dict[str, int] = {}
    seen: set[str] = set()
    n_fragments = 0
    n_unique = 0
    n_duplicate = 0
    n_malformed = 0
    n_missing_barcode = 0
    unique_keys: set[tuple[str, str, str, str]] = set()
    try:
        with opener(file_path, "rt", errors="replace") as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.lower().startswith("chrom"):
                    continue
                if line in seen:
                    n_duplicate += 1
                seen.add(line)
                fields = line.split("\t")
                if len(fields) < 3:
                    n_malformed += 1
                    continue
                try:
                    start = int(fields[1])
                    end = int(fields[2])
                except ValueError:
                    n_malformed += 1
                    continue
                if end <= start:
                    n_malformed += 1
                    continue
                barcode = fields[3].strip() if len(fields) > 3 else ""
                if not barcode or barcode == ".":
                    n_missing_barcode += 1
                    barcode = ""
                n_fragments += 1
                key = (fields[0], fields[1], fields[2], barcode)
                if key not in unique_keys:
                    n_unique += 1
                    unique_keys.add(key)
                if barcode:
                    per_cell[barcode] = per_cell.get(barcode, 0) + 1
    except OSError as exc:
        result["note"] = str(exc)
        return result
    zero_cells = 0
    counts = list(per_cell.values())
    if allowlist:
        allowed = {item.strip() for item in allowlist if item and item.strip()}
        for barcode in allowed:
            if barcode not in per_cell:
                zero_cells += 1
                counts.append(0)
    result.update({
        "ok": True,
        "n_fragments": n_fragments,
        "n_unique_fragments": n_unique,
        "n_duplicate_records": n_duplicate,
        "n_malformed": n_malformed,
        "n_missing_barcode": n_missing_barcode,
        "n_barcodes": len(per_cell),
        "n_zero_fragment_cells": zero_cells,
        "zero_fragment_cells_included": bool(allowlist),
        "fragments_per_cell_median": _quantile(counts, 0.5),
        "fragments_per_cell_p10": _quantile(counts, 0.1),
        "fragments_per_cell_p90": _quantile(counts, 0.9),
        "filters": "valid coordinates; header and malformed rows excluded from the fragment total",
    })
    return result


def build_data_profile(
    *,
    assay: str | None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    alignment: dict[str, Any] | None = None,
    depth_match: dict[str, Any] | None = None,
    fragment_path: str | None = None,
    allowlist: list[str] | None = None,
) -> dict[str, Any]:
    """Record where each count came from.

    An explicit user count wins. A file count is adopted only when the user
    did not supply that field and the file unit is the field's own unit.
    Mapped alignments are kept for audit and are not stored as reads.
    """
    canon = normalize_assay(assay) if assay else None
    provenance: dict[str, str] = {}
    notes: list[str] = []
    user_counts = {"n_reads": n_reads, "n_fragments": n_fragments, "n_barcodes": n_barcodes}
    file_counts: dict[str, dict[str, Any]] = {}
    file_counted = False
    fragment_stats: dict[str, Any] | None = None
    paired_end = None if alignment is None else alignment.get("paired_end")
    counting_method = None
    counting_unit = None
    if fragment_path:
        fragment_stats = profile_fragment_file(fragment_path, allowlist=allowlist)
        if fragment_stats.get("ok"):
            file_counted = True
            for field, key, unit in (
                ("n_fragments", "n_fragments", "fragments"),
                ("n_barcodes", "n_barcodes", "cells"),
            ):
                state, measured = _count_state(fragment_stats.get(key))
                if state != "present" or measured is None:
                    continue
                file_counts[field] = {
                    "value": measured, "unit": unit, "adoptable": True,
                    "method": "fragment_tsv_rows",
                }
        else:
            notes.append(str(fragment_stats.get("note") or "the fragment file was not counted"))
    if alignment is not None:
        counted = library_counts_from_alignment(alignment, canon)
        if counted.get("ok"):
            file_counted = True
            measured = _positive(counted.get("n_reads"))
            if measured is not None and str(counted.get("unit") or "") == "alignments":
                file_counts["n_reads"] = {
                    "value": measured, "unit": "alignments", "adoptable": False,
                    "method": "idxstats_mapped_records",
                }
                notes.append(
                    "BAM idxstats mapped alignments were recorded for audit and "
                    "were not used as reads.")
            elif measured is not None:
                file_counts["n_reads"] = {
                    "value": measured, "unit": "reads", "adoptable": True,
                    "method": str(counted.get("source") or "alignment"),
                }
        else:
            notes.append(str(counted.get("note") or "the input file was not counted"))

    resolved: dict[str, float | None] = {}
    for field in _COUNT_FIELDS:
        state, number = _count_state(user_counts.get(field))
        audit = file_counts.get(field)
        if state == "invalid":
            provenance[field] = "invalid"
            notes.append(f"{field} is not a valid count and was not used")
            resolved[field] = None
            continue
        if state == "present":
            provenance[field] = "user_supplied"
            resolved[field] = number
            if audit and audit.get("value") != number:
                notes.append(
                    f"{field} uses the user value {number:g}. "
                    f"The file count {audit['value']:g} {audit['unit']} was not applied.")
            continue
        if audit and audit.get("adoptable") and audit.get("value") is not None:
            provenance[field] = "file_calculated"
            resolved[field] = float(audit["value"])
            counting_method = audit.get("method")
            counting_unit = audit.get("unit")
            continue
        provenance[field] = "missing"
        resolved[field] = None
    if (
        resolved["n_reads"] is None
        and file_counts.get("n_reads", {}).get("unit") == "alignments"
    ):
        counting_unit = "alignments"
        counting_method = "idxstats_mapped_records"

    fragments_per_cell = None
    quantiles = None
    median = None if not fragment_stats else fragment_stats.get("fragments_per_cell_median")
    distribution_present = bool(
        fragment_stats and fragment_stats.get("ok") and median is not None)
    if distribution_present:
        quantiles = {
            "median": median,
            "p10": fragment_stats.get("fragments_per_cell_p10"),
            "p90": fragment_stats.get("fragments_per_cell_p90"),
            "zero_fragment_cells": fragment_stats.get("n_zero_fragment_cells"),
            "zero_fragment_cells_included": fragment_stats.get("zero_fragment_cells_included"),
            "provenance": "file_calculated",
        }
        fragments_per_cell = float(median)
        provenance["fragments_per_cell"] = "file_calculated"
        provenance["per_cell_quantiles"] = "file_calculated"
    elif fragment_stats and not fragment_stats.get("ok") and "missing" not in str(fragment_stats.get("note") or ""):
        provenance["fragments_per_cell"] = "invalid"
        provenance["per_cell_quantiles"] = "invalid"
    elif (
        canon == "scATAC"
        and resolved["n_fragments"] is not None
        and isinstance(resolved["n_barcodes"], (int, float))
        and resolved["n_barcodes"] > 0
    ):
        fragments_per_cell = resolved["n_fragments"] / resolved["n_barcodes"]
        provenance["fragments_per_cell"] = "calculated_mean_only"
        provenance["per_cell_quantiles"] = "missing"
        notes.append(
            "fragments per cell is the mean of the two totals. "
            "Per-cell quantiles were not calculated because no per-cell counts were read.")
    else:
        provenance["fragments_per_cell"] = "missing"
        provenance["per_cell_quantiles"] = "missing"

    if canon == "scATAC":
        unit = "barcodes"
        scale_count = resolved["n_barcodes"]
        if resolved["n_fragments"] and not resolved["n_barcodes"]:
            notes.append(
                "scATAC depth uses barcode counts. A fragment total was not placed on that grid.")
    elif canon == "deaminase":
        unit = "reads"
        scale_count = resolved["n_reads"] if resolved["n_reads"] is not None else resolved["n_fragments"]
        notes.append(
            "Deaminase time uses the published library read totals, K562 105000000 and GM12878 250000000. A read count is placed on that grid before pseudo-cutsite.")
    else:
        if counting_unit == "alignments":
            unit = "alignments"
            scale_count = resolved["n_reads"]
        else:
            unit = "reads" if resolved["n_reads"] is not None else "fragments"
            scale_count = resolved["n_reads"] if resolved["n_reads"] is not None else resolved["n_fragments"]

    missing = [field for field in _COUNT_FIELDS if provenance.get(field) == "missing"]
    if canon == "scATAC":
        complete = resolved["n_barcodes"] is not None
    else:
        complete = scale_count is not None
    match = depth_match or {}
    return {
        "assay": canon,
        "input_type": "file" if file_counted else ("user" if complete else "unavailable"),
        "n_reads": resolved["n_reads"],
        "n_fragments": resolved["n_fragments"],
        "n_barcodes": resolved["n_barcodes"],
        "n_cells": resolved["n_barcodes"] if canon == "scATAC" else None,
        "fragments_per_cell": None if fragments_per_cell is None else round(fragments_per_cell, 2),
        "per_cell_quantiles": quantiles,
        "paired_end": paired_end,
        "counting_method": counting_method,
        "counting_unit": counting_unit or ("reads" if resolved["n_reads"] is not None else None),
        "fragment_stats": fragment_stats,
        "scale_count": scale_count,
        "scale_unit": unit if complete else None,
        "depth_label": match.get("depth"),
        "library_fraction": match.get("library_fraction"),
        "reference_cell_line": match.get("cell_line"),
        "provenance": provenance,
        "complete": complete,
        "missing": missing,
        "notes": notes,
        "counted_from_file": file_counted,
        "file_counts": file_counts,
        "scale_source": (
            "user_supplied" if provenance.get(
                "n_barcodes" if canon == "scATAC" else "n_reads"
            ) == "user_supplied"
            else "file_derived" if any(
                provenance.get(field) == "file_calculated" for field in _COUNT_FIELDS
            ) else None
        ),
    }

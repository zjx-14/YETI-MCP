"""Map a new library's read or fragment count onto the benchmark depth grid.

The tables are stored as 5/10/25/50/100 percent of the published K562 and
GM12878 libraries. A new sample has no such percentage. This module compares
its count with those full-depth sizes and picks the nearest grid point.

Counts are the published approximations. They are not read from result files.
scATAC was downsampled by barcode, and the paper does not give full-library
fragment totals, so a fragment count is not placed on that grid.
"""

from __future__ import annotations

from typing import Any

from .registry import normalize_assay

_FRACTIONS = (
    (0.05, "5pct"),
    (0.10, "10pct"),
    (0.25, "25pct"),
    (0.50, "50pct"),
    (1.00, "100pct"),
)

# Full-depth library sizes from the methods section. unit is what was counted.
_REFERENCES: dict[str, list[dict[str, Any]]] = {
    "DNase-seq": [
        {"cell_line": "K562", "n": 328_000_000, "unit": "reads"},
        {"cell_line": "GM12878", "n": 38_600_000, "unit": "reads"},
    ],
    "ATAC-seq": [
        {"cell_line": "K562", "n": 229_000_000, "unit": "reads"},
        {"cell_line": "GM12878", "n": 47_000_000, "unit": "reads"},
    ],
    "deaminase": [
        {"cell_line": "K562", "n": 105_000_000, "unit": "reads"},
        {"cell_line": "GM12878", "n": 250_000_000, "unit": "reads"},
    ],
    "scATAC": [
        {"cell_line": "K562", "n": 12_621, "unit": "barcodes"},
        {"cell_line": "GM12878", "n": 67_418, "unit": "barcodes"},
    ],
}


def curve_depth_unit(assay: str | None) -> str | None:
    """Depth unit of the published resource curve for this assay.

    The unit comes from the published library definition, not from a filename
    or a numeric magnitude. Deaminase uses the methods-section read totals,
    K562 105000000 and GM12878 250000000.
    """
    canon = normalize_assay(assay) if assay else None
    refs = _REFERENCES.get(canon or "") or []
    unit = refs[0]["unit"] if refs else None
    if unit in {"reads", "barcodes"}:
        return unit
    return None


def units_compatible(input_unit: str | None, curve_unit: str | None) -> bool:
    """True only when the input counter and the curve use the same unit."""
    if not input_unit or not curve_unit:
        return False
    return input_unit == curve_unit


def _fmt(n: float) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}e6"
    return f"{n:.0f}"


def match_library_depth(
    assay: str,
    *,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
) -> dict[str, Any]:
    """Return the benchmark depth whose reference library is closest to this count."""
    canon = normalize_assay(assay)
    refs = _REFERENCES.get(canon) or []
    unit = refs[0]["unit"] if refs else None
    if unit == "barcodes" and n_barcodes is None and n_fragments is not None:
        return {
            "matched": False,
            "assay": canon,
            "count": n_fragments,
            "given": "fragments",
            "note": (
                "scATAC benchmark depths are fractions of barcodes "
                f"(K562 {refs[0]['n']}, GM12878 {refs[1]['n']}), not fragment counts. "
                "Pass n_barcodes to use that grid."
            ),
        }
    if unit == "barcodes":
        count = n_barcodes
        given = "barcodes"
    elif n_reads is not None:
        count = n_reads
        given = "reads"
    else:
        count = n_fragments
        given = "fragments"
    if not refs or count is None or count <= 0:
        return {
            "matched": False,
            "assay": canon,
            "note": "no read, fragment, or barcode count to place on the benchmark grid",
        }
    if unit == "barcodes" and given != "barcodes":
        return {
            "matched": False,
            "assay": canon,
            "count": count,
            "given": given,
            "note": (
                "scATAC benchmark depths are fractions of barcodes "
                f"(K562 {refs[0]['n']}, GM12878 {refs[1]['n']}), not fragment counts. "
                "Pass n_barcodes to use that grid."
            ),
        }
    if unit == "reads" and given == "fragments":
        # A fragment file is the library the user has. Compare it as a count of
        # molecules against the published read totals and say so.
        pass

    best: tuple[float, dict[str, Any], float, str] | None = None
    deeper_than = max(r["n"] for r in refs)
    for ref in refs:
        for frac, label in _FRACTIONS:
            expected = ref["n"] * frac
            err = abs(count - expected) / expected
            if best is None or err < best[0]:
                best = (err, ref, frac, label)
    assert best is not None
    err, ref, frac, label = best
    if count > deeper_than:
        label = "100pct"
        note = (
            f"{_fmt(count)} {given} is deeper than every published full library "
            f"for {canon} (max {_fmt(deeper_than)} {unit}). Using the 100% table."
        )
        frac = count / deeper_than
        cell = max(refs, key=lambda r: r["n"])["cell_line"]
        ref_n = float(deeper_than)
    else:
        cell = ref["cell_line"]
        ref_n = float(ref["n"])
        note = (
            f"{_fmt(count)} {given} is nearest to {cell} {canon} at {label} "
            f"({_fmt(ref['n'] * frac)} {unit}, {frac:.0%} of {_fmt(ref['n'])}). "
            "That percentage belongs to the benchmark library, not to this sample."
        )
    return {
        "matched": True,
        "assay": canon,
        "depth": label,
        "cell_line": cell,
        "fraction": round(frac, 4),
        "library_fraction": round(count / ref_n, 4) if ref_n else None,
        "count": count,
        "given": given,
        "reference_unit": unit,
        "relative_error": round(err, 4),
        "note": note,
    }


_GRIDS = (0.05, 0.10, 0.25, 0.50, 1.00)
_SCALABLE = {"exact_match", "compatible_nearest_match", "interpolatable", "out_of_range"}
_REFERENCE_SOURCE = "methods_section_full_library_approximation"
_EXACT_NOTE = (
    " exact_match is a numerical match to that stored published approximation "
    "or its grid fraction, not proof that this library is the frozen benchmark BAM."
)


def canonical_cell_line(value: str | None) -> str | None:
    """Return K562 or GM12878 when the text names that line. Do not guess from a count."""
    text = str(value or "").strip()
    if not text:
        return None
    folded = text.upper().replace("-", "").replace("_", "").replace(" ", "")
    if folded.startswith("GM12878"):
        return "GM12878"
    if folded.startswith("K562"):
        return "K562"
    return None


def _reference_basis() -> dict[str, Any]:
    return {
        "match_basis": "published_reference_count",
        "reference_is_approximate": True,
        "reference_source": _REFERENCE_SOURCE,
    }


def _cell_gate(refs: list[dict[str, Any]], cell_line: str | None, canon: str,
               benchmark_unit: str | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Pick one published curve, or refuse when the cell line is missing or unknown."""
    names = [str(row["cell_line"]) for row in refs]
    if cell_line is None:
        if len(set(names)) <= 1 and refs:
            return refs[0], None
        return None, {
            "matched": False,
            "assay": canon,
            "status": "cell_line_required",
            "cell_line": None,
            "user_unit": None,
            "benchmark_unit": benchmark_unit,
            "reference_is_approximate": True,
            "reference_source": _REFERENCE_SOURCE,
            "match_basis": "cell_line_not_resolved",
            "provenance": "cell_line_required",
            "note": (
                f"{canon} has separate published curves for {', '.join(names)}. "
                "No cell line was given, so neither curve was selected."
            ),
        }
    chosen = canonical_cell_line(cell_line)
    if chosen is None or chosen not in names:
        shown = cell_line if chosen is None else chosen
        return None, {
            "matched": False,
            "assay": canon,
            "status": "unsupported_cell_line",
            "cell_line": None,
            "user_unit": None,
            "benchmark_unit": benchmark_unit,
            "reference_is_approximate": True,
            "reference_source": _REFERENCE_SOURCE,
            "match_basis": "cell_line_not_resolved",
            "provenance": "cell_line_conflict",
            "note": (
                f"{shown} is not a published calibration cell line for {canon} "
                f"({', '.join(names)}). No curve was selected."
            ),
        }
    return next(row for row in refs if row["cell_line"] == chosen), None


def _place_on_reference(canon: str, ref: dict[str, Any], count: float, given: str,
                        read_provenance: str | None) -> dict[str, Any]:
    """Place ``count`` on one cell line's published total. The total is approximate."""
    ref_n = float(ref["n"])
    frac = count / ref_n if ref_n else 0.0
    nearest = min(_FRACTIONS, key=lambda item: abs(frac - item[0]))
    label = "100pct" if frac > 1 else nearest[1]
    cell = ref["cell_line"]
    if frac > 1:
        status = "out_of_range"
        note = (
            f"{_fmt(count)} {given} is deeper than the published {cell} {canon} "
            f"library ({_fmt(ref_n)} {ref['unit']}, a methods-section approximation). "
            "It is outside the measured grid."
        )
    elif any(abs(frac - grid) <= 0.005 for grid in _GRIDS):
        status = "exact_match"
        note = (
            f"{_fmt(count)} {given} matches the stored {cell} {canon} {label} reference "
            f"({_fmt(ref_n * nearest[0])} of {_fmt(ref_n)}). "
            "That published total is a methods-section approximation and was not "
            "re-counted from the frozen BAM."
            + _EXACT_NOTE
        )
    elif any(abs(frac - grid) / grid <= 0.05 for grid in _GRIDS):
        status = "compatible_nearest_match"
        note = (
            f"{_fmt(count)} {given} is within 5% of {cell} {canon} {label} "
            f"({_fmt(ref_n * nearest[0])} of the published {_fmt(ref_n)}). "
            "This is a nearest-grid match to an approximate published total, not an exact_match."
        )
    else:
        status = "interpolatable"
        note = (
            f"{_fmt(count)} {given} falls between published {cell} {canon} grid points "
            f"(nearest label {label}, {frac:.0%} of {_fmt(ref_n)}). "
            "The published total is a methods-section approximation."
        )
    if status == "exact_match" and read_provenance == "file_calculated":
        status = "compatible_nearest_match"
        note = (
            f"{_fmt(count)} {given} equals the stored {cell} {canon} {label} number, "
            "but the file count is idxstats mapped records. This is compatible_nearest_match, "
            "not an exact recount of the published library or the frozen BAM."
        )
    return {
        "matched": True,
        "assay": canon,
        "status": status,
        "depth": label,
        "cell_line": cell,
        "fraction": round(min(frac, 1.0) if frac > 1 else nearest[0], 4),
        "library_fraction": round(frac, 4),
        "count": count,
        "given": given,
        "user_unit": given,
        "benchmark_unit": ref["unit"],
        "counting_unit": given,
        "user_count": count,
        "benchmark_count": round(ref_n * min(frac, 1.0), 4) if frac else None,
        "reference_unit": ref["unit"],
        "note": note,
        **_reference_basis(),
    }


def calibrate_depth(
    assay: str,
    *,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    paired_end: bool | None = None,
    read_provenance: str | None = None,
    counting_unit: str | None = None,
    cell_line: str | None = None,
) -> dict[str, Any]:
    """Place a count on one cell line's published grid when the units match.

    ``match_library_depth`` still answers the raw nearest-library question for
    job sizing. Recommendation uses this function and does not choose a cell
    line from the count.
    """
    canon = normalize_assay(assay)
    refs = _REFERENCES.get(canon) or []
    benchmark_unit = refs[0]["unit"] if refs else None

    def unsupported(user_unit: str, note: str) -> dict[str, Any]:
        return {
            "matched": False,
            "assay": canon,
            "status": "unsupported_unit",
            "user_unit": user_unit,
            "counting_unit": user_unit,
            "benchmark_unit": benchmark_unit,
            "user_count": None,
            "benchmark_count": None,
            "reference_is_approximate": True,
            "reference_source": _REFERENCE_SOURCE,
            "match_basis": "unit_incompatible",
            "provenance": "unit_mismatch",
            "cell_line": canonical_cell_line(cell_line),
            "note": note,
        }

    if canon == "scATAC":
        if n_barcodes is None:
            return unsupported(
                "fragments" if n_fragments is not None else "unspecified",
                "scATAC benchmark depths are fractions of barcodes. "
                "A fragment total is not a cell count, and per-cell depth is not on this grid.",
            )
        if n_barcodes <= 0:
            return {
                "matched": False, "assay": canon, "status": "unavailable",
                "user_unit": "barcodes", "benchmark_unit": "barcodes",
                "note": "a zero barcode count is not placed on the benchmark grid",
            }
        ref, blocked = _cell_gate(refs, cell_line, canon, "barcodes")
        if blocked:
            blocked["user_unit"] = "barcodes"
            blocked["counting_unit"] = "barcodes"
            blocked["user_count"] = n_barcodes
            return blocked
        assert ref is not None
        numerical = _place_on_reference(canon, ref, float(n_barcodes), "barcodes", None)
        numerical["per_cell_depth"] = "not_benchmark_calibrated"
        numerical["cell_match"] = numerical["status"]
        numerical["status"] = "partial_match"
        numerical["note"] = (
            numerical["note"]
            + " This matches cell count only. Per-cell depth is not benchmark-calibrated."
        )
        return numerical
    if paired_end and read_provenance == "file_calculated":
        return unsupported(
            "alignments",
            "The BAM index counted mapped alignment records. Paired-end data stores "
            "two records for one fragment, and the benchmark depth table is a published "
            "read total. Alignment records were not matched to that reads curve "
            "and the count was not divided by two.",
        )
    alignment_units = {"alignments", "paired_alignment_records", "mapped_alignment_records"}
    file_alignments = (
        read_provenance == "file_calculated"
        and counting_unit != "reads"
        and n_barcodes is None
    )
    if counting_unit in alignment_units or file_alignments:
        return unsupported(
            "alignments",
            "Mapped alignment records are not reads. They were not matched to the "
            "reads-based resource curve, and the count was not divided by two.",
        )
    if n_reads is None and n_fragments is not None:
        return unsupported(
            "fragments",
            "This count is fragments. ATAC-seq, DNase-seq, and deaminase benchmark depths are "
            "percentages of a published read total, so a fragment count is not placed on that grid.",
        )
    if n_reads is None:
        return {
            "matched": False,
            "assay": canon,
            "status": "unavailable",
            "user_unit": None,
            "benchmark_unit": benchmark_unit,
            "note": "no read count to place on the benchmark read grid",
        }
    if n_reads <= 0:
        return {
            "matched": False,
            "assay": canon,
            "status": "unavailable",
            "user_unit": "reads",
            "benchmark_unit": benchmark_unit,
            "note": "a zero read count is not placed on the benchmark grid",
        }
    ref, blocked = _cell_gate(refs, cell_line, canon, "reads")
    if blocked:
        blocked["user_unit"] = "reads"
        blocked["counting_unit"] = "reads"
        blocked["user_count"] = n_reads
        return blocked
    assert ref is not None
    hit = _place_on_reference(canon, ref, float(n_reads), "reads", read_provenance)
    hit["benchmark_definition"] = (
        "Methods-section full-library read approximation. "
        "Not re-counted from result files. A depth label is that percentage of the "
        "published total. idxstats mapped records drop unmapped reads and are not duplicate-filtered."
    )
    return hit

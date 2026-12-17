"""Load published full-library scale references for training count derivation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from ..depth_match import canonical_cell_line
from ..registry import normalize_assay

_CFG = (
    Path(__file__).resolve().parents[2]
    / "config"
    / "benchmark_scale_reference.yaml"
)


def _load_raw() -> dict[str, Any]:
    if not _CFG.is_file():
        return {}
    text = _CFG.read_text(encoding="utf-8")
    payload = yaml.safe_load(text) or {}
    return payload.get("scale_reference") or {}


def full_library_scale(assay: str, cell_line: str | None) -> dict[str, Any] | None:
    """Return {unit, n, provenance} for one assay and cell line."""
    canon = normalize_assay(assay)
    cell = canonical_cell_line(cell_line)
    if not canon or not cell:
        return None
    block = _load_raw().get(canon) or {}
    n = block.get(cell)
    if n is None:
        return None
    try:
        count = float(n)
    except (TypeError, ValueError):
        return None
    if count <= 0:
        return None
    unit = str(block.get("unit") or "")
    return {
        "unit": unit,
        "n": count,
        "provenance": str(block.get("provenance") or "unknown"),
        "cell_line": cell,
        "assay": canon,
    }


def derive_primary_count(
    assay: str,
    cell_line: str | None,
    *,
    down_sampling_pct: float,
    primary_unit: str,
) -> dict[str, Any]:
    """Map benchmark down_sampling_pct to an approximate primary-scale count."""
    ref = full_library_scale(assay, cell_line)
    if ref is None:
        return {
            "ok": False,
            "primary_scale": None,
            "primary_unit": primary_unit,
            "note": f"No verified full-library {primary_unit} total for {assay} {cell_line}.",
        }
    if ref["unit"] != primary_unit:
        return {
            "ok": False,
            "primary_scale": None,
            "primary_unit": primary_unit,
            "note": (
                f"Reference unit {ref['unit']!r} does not match profile unit {primary_unit!r}."
            ),
        }
    frac = float(down_sampling_pct) / 100.0
    if frac <= 0:
        return {"ok": False, "primary_scale": None, "note": "Invalid down_sampling_pct."}
    count = frac * ref["n"]
    return {
        "ok": True,
        "primary_scale": round(count, 4),
        "primary_unit": primary_unit,
        "library_fraction": round(frac, 6),
        "reference_total": ref["n"],
        "reference_provenance": ref["provenance"],
        "note": (
            f"Derived {count:.4g} {primary_unit} from {frac:.0%} of "
            f"verified full-library reference ({ref['provenance']})."
        ),
    }


def scale_reference_status() -> dict[str, Any]:
    """JSON-serializable coverage of reference totals."""
    raw = _load_raw()
    out = {}
    for assay, block in raw.items():
        out[assay] = {
            "unit": block.get("unit"),
            "provenance": block.get("provenance"),
            "cell_lines": {
                cell: (n is not None and float(n) > 0)
                for cell in ("K562", "GM12878")
                for n in [block.get(cell)]
            },
        }
    return out
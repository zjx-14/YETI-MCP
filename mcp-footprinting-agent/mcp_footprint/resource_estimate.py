"""Runtime and memory along the recorded depth curve.

A value is measured only at a recorded depth, interpolated only between two
recorded depths, or extrapolated outside that range. One recorded depth is not
scaled. Figure-2 Overall and Accuracy are not estimated here.
"""

from __future__ import annotations

from typing import Any

from .catalog import BenchmarkCatalog

_GRID = (
    ("5pct", 0.05),
    ("10pct", 0.10),
    ("25pct", 0.25),
    ("50pct", 0.50),
    ("100pct", 1.00),
)
_ON_GRID = 0.05
_HARDWARE = (
    "Resource rows record wall hours, peak memory, and gpu hours only. "
    "They do not record the host, CPU model, or core count. "
    "The number is a benchmark-environment reference, not a prediction for the user's machine."
)


def _round(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 2)


def _status_fields(*, evidence: str, provenance: str, value: float | None,
                   constraint: float | None, comparable: bool) -> dict[str, Any]:
    """Ranking value and the separate hard-constraint value.

    ``status`` is exact, interpolated, extrapolated, or unavailable.
    ``evidence`` keeps the historical label so existing readers still work.
    """
    status = {
        "measured": "exact",
        "interpolated": "interpolated",
        "extrapolated": "extrapolated",
        "published_core": "exact",
        "unavailable": "unavailable",
    }.get(evidence, "unavailable")
    return {
        "evidence": evidence,
        "status": status,
        "provenance": provenance,
        "value": value,
        "ranking_value": value if comparable else None,
        "constraint_value": constraint if comparable or evidence == "interpolated" else None,
        "comparable": comparable,
    }


def _place(series: dict[str, dict[str, Any]], fraction: float | None) -> dict[str, Any]:
    points = []
    for label, grid in _GRID:
        stat = series.get(label)
        if stat and stat.get("n") and isinstance(stat.get("median"), (int, float)):
            points.append((grid, label, stat))
    if fraction is None or fraction <= 0 or not points:
        return {
            **_status_fields(
                evidence="unavailable", provenance="missing_curve",
                value=None, constraint=None, comparable=False,
            ),
            "method": None,
            "limit_value": None,
            "note": "no recorded resource curve for this library size",
        }
    nearest = min(points, key=lambda item: abs(fraction - item[0]) / item[0])
    relative = abs(fraction - nearest[0]) / nearest[0]
    if relative <= _ON_GRID:
        stat = nearest[2]
        recorded = _round(stat["median"])
        return {
            **_status_fields(
                evidence="measured", provenance="depth_curve_exact",
                value=recorded, constraint=recorded, comparable=True,
            ),
            "depth": nearest[1],
            "method": "median_of_recorded_runs",
            "range": [_round(stat["min"]), _round(stat["max"])],
            "n": stat["n"],
            "limit_value": recorded,
            "note": (
                f"{stat['n']} recorded run(s) at {nearest[1]}. "
                "The ranking value and the hard-constraint value are this recorded measurement. "
                "It is a benchmark-environment reference, not a prediction for the user's machine."
            ),
        }
    inside = points[0][0] < fraction < points[-1][0]
    if inside and len(points) >= 2:
        left = max((item for item in points if item[0] < fraction), key=lambda item: item[0])
        right = min((item for item in points if item[0] > fraction), key=lambda item: item[0])
        span = right[0] - left[0]
        weight = 0.0 if span == 0 else (fraction - left[0]) / span
        value = _round(left[2]["median"] + weight * (right[2]["median"] - left[2]["median"]))
        higher = _round(right[2]["median"])
        lower = _round(left[2]["median"])
        return {
            **_status_fields(
                evidence="interpolated", provenance="depth_curve_interpolated",
                value=value, constraint=higher, comparable=True,
            ),
            "method": "linear_between_measured_depths",
            "between": [left[1], right[1]],
            "bracket_values": [lower, higher],
            "higher_depth_endpoint": {"depth": right[1], "value": higher},
            "limit_value": higher,
            "note": (
                f"Estimated value {value} is interpolated between {left[1]} and {right[1]}. "
                f"The hard constraint uses the higher-depth endpoint {right[1]} ({higher}). "
                "This is not a measurement at the user's depth."
            ),
        }
    if len(points) < 2:
        return {
            **_status_fields(
                evidence="unavailable", provenance="out_of_range",
                value=None, constraint=None, comparable=False,
            ),
            "method": None,
            "limit_value": None,
            "nearest_reference": {
                "depth": nearest[1],
                "value": _round(nearest[2]["median"]),
            },
            "note": "one measured depth does not support extrapolation",
        }
    anchor = points[-1] if fraction > points[-1][0] else points[0]
    scaled = _round(float(anchor[2]["median"]) * (fraction / anchor[0]))
    return {
        **_status_fields(
            evidence="extrapolated", provenance="out_of_range",
            value=scaled, constraint=None, comparable=False,
        ),
        "method": "proportional_to_nearest_measured_depth",
        "anchor": anchor[1],
        "limit_value": None,
        "note": (
            f"Input depth is outside the recorded curve; proportional to {anchor[1]}. "
            "Extrapolated values are not used for ranking or hard resource limits."
        ),
    }


def unavailable_estimate(provenance: str, note: str, depth_unit: str | None = None) -> dict[str, Any]:
    """A resource estimate that must not be ranked or pass a hard limit."""
    block = {
        "evidence": "unavailable",
        "status": "unavailable",
        "provenance": provenance,
        "value": None,
        "ranking_value": None,
        "constraint_value": None,
        "comparable": False,
        "method": None,
        "limit_value": None,
        "depth_unit": depth_unit,
        "note": note,
    }
    return {
        "wall_hours": None,
        "peak_mem_gb": None,
        "estimated_wall_hours": None,
        "estimated_peak_mem_gb": None,
        "constraint_wall_hours": None,
        "constraint_peak_mem_gb": None,
        "depth_unit": depth_unit,
        "provenance": provenance,
        "wall": dict(block),
        "memory": dict(block),
        "gpu_memory": {
            "evidence": "unavailable",
            "value": None,
            "note": "GPU memory is not in the resource table.",
        },
        "hardware": {"recorded": False, "note": _HARDWARE},
        "sample_scope": None,
        "samples": [],
        "sample_note": note,
        "library_fraction": None,
        "note": note,
    }


def estimate_resources(
    catalog: BenchmarkCatalog,
    caller: str,
    assay: str | None,
    *,
    library_fraction: float | None,
    cell_line: str | None = None,
) -> dict[str, Any]:
    """Estimate wall time and peak memory for one caller at one library fraction."""
    curve = catalog.resource_curve(caller, assay, cell_line)
    wall = _place(curve["wall"], library_fraction)
    memory = _place(curve["memory"], library_fraction)
    depth_unit = curve.get("depth_unit")
    for block in (wall, memory):
        block["depth_unit"] = depth_unit
    scope = str(curve.get("scope") or "")
    sample_note = None
    if scope.startswith("unmatched:"):
        cell = scope.split(":", 1)[1]
        missing = (
            f"No resource rows match cell line {cell}. "
            "Other cell lines were not used."
        )
        for block in (wall, memory):
            block.clear()
            block.update({
                **_status_fields(
                    evidence="unavailable", provenance="cell_line_conflict",
                    value=None, constraint=None, comparable=False,
                ),
                "method": None,
                "limit_value": None,
                "depth_unit": depth_unit,
                "note": missing,
            })
        sample_note = missing + " Runtime and memory are unavailable."
    elif curve.get("expanded_pseudocutsite"):
        sample_note = (
            "Recorded deaminase rows are labeled pseudocutsite_expanded. "
            "ACCESS-ATAC's benchmark design uses the original deaminase sample. "
            "These rows were not rewritten."
        )
    return {
        "wall_hours": wall["ranking_value"],
        "peak_mem_gb": memory["ranking_value"],
        "estimated_wall_hours": wall["ranking_value"],
        "estimated_peak_mem_gb": memory["ranking_value"],
        "constraint_wall_hours": wall.get("constraint_value"),
        "constraint_peak_mem_gb": memory.get("constraint_value"),
        "depth_unit": depth_unit,
        "wall": wall,
        "memory": memory,
        "gpu_memory": {
            "evidence": "unavailable",
            "value": None,
            "note": "GPU memory is not in the resource table.",
        },
        "hardware": {"recorded": False, "note": _HARDWARE},
        "sample_scope": curve["scope"],
        "samples": curve["samples"],
        "sample_note": sample_note,
        "library_fraction": library_fraction,
    }


def published_resource(evidence: dict[str, Any], *, declared_depth: bool) -> dict[str, Any]:
    """Label benchmark core time, or a declared depth row, when no library was counted."""
    kind = "measured" if declared_depth else "published_core"
    note = (
        "Declared benchmark depth. The library was not counted from a file."
        if declared_depth else
        "Library size was not counted. Runtime and memory are the published benchmark core values, "
        "not a scaled prediction."
    )

    def block(field: str) -> dict[str, Any]:
        value = evidence.get(field)
        present = isinstance(value, (int, float))
        recorded = None if not present else round(float(value), 4)
        provenance = "declared_depth" if declared_depth else "published_core"
        fields = _status_fields(
            evidence=kind if present else "unavailable",
            provenance=provenance if present else "missing_input",
            value=recorded,
            constraint=recorded,
            comparable=present,
        )
        return {
            **fields,
            "method": "recorded_table" if present else None,
            "limit_value": recorded,
            "depth_unit": evidence.get("depth_unit"),
            "note": note,
        }

    wall = block("wall_hours")
    memory = block("peak_mem_gb")
    return {
        "wall_hours": wall["ranking_value"],
        "peak_mem_gb": memory["ranking_value"],
        "estimated_wall_hours": wall["ranking_value"],
        "estimated_peak_mem_gb": memory["ranking_value"],
        "constraint_wall_hours": wall.get("constraint_value"),
        "constraint_peak_mem_gb": memory.get("constraint_value"),
        "depth_unit": evidence.get("depth_unit"),
        "wall": wall,
        "memory": memory,
        "gpu_memory": {
            "evidence": "unavailable",
            "value": None,
            "note": "GPU memory is not in the resource table.",
        },
        "hardware": {"recorded": False, "note": _HARDWARE},
        "sample_scope": None,
        "samples": [],
        "sample_note": None,
        "library_fraction": None,
        "note": note,
    }


def describe_resource(block: dict[str, Any], noun: str, unit: str) -> str:
    """One sentence that keeps the estimate's status and the constraint value apart."""
    status = str(block.get("status") or block.get("evidence") or "unavailable")
    provenance = str(block.get("provenance") or "")
    if provenance == "unit_mismatch" or (status == "unavailable" and provenance):
        return f"{noun} unavailable: {block.get('note') or provenance}."
    if status == "interpolated":
        between = block.get("between") or ["?", "?"]
        return (
            f"Estimated {noun}: {block.get('value')} {unit} "
            f"(interpolated between {between[0]} and {between[1]}). "
            f"Conservative constraint value: {block.get('constraint_value')} {unit} "
            f"({between[1]} endpoint). "
            "This is a benchmark-environment reference, not a prediction for the user's machine."
        )
    if provenance == "peak_downsampling_tier":
        return (
            f"Estimated {noun}: {block.get('value')} {unit} "
            f"(cut-site tier {block.get('downsampling_tier')}). "
            "The tier is not a read or fragment count."
        )
    if provenance == "published_core":
        return (
            f"{noun} {block.get('value')} {unit} is the published benchmark core value. "
            "The input count was not placed on a resource curve. "
            "This is not a prediction for the user's machine."
        )
    if status == "exact":
        return (
            f"Estimated {noun}: {block.get('value')} {unit} "
            f"(exact recorded depth {block.get('depth') or 'core'}). "
            "Benchmark-environment reference, not a prediction for the user's machine."
        )
    if status == "extrapolated" and block.get("provenance") == "resource_engine":
        return (
            f"Estimated {noun}: {block.get('value')} {unit} "
            "(fitted beyond the training range). "
            "Benchmark-environment reference, not a prediction for the user's machine."
        )
    if status == "extrapolated":
        return (
            f"{noun} is extrapolated and is not used for ranking or hard limits. "
            f"{block.get('note') or ''}"
        ).strip()
    return f"{noun} status {status} ({block.get('value')} {unit})."

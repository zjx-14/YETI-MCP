"""Recommendation engine.

Balanced and explicit preference scores are weighted normalized Borda points of recorded
benchmark cells. A single accuracy, robustness, speed, or memory goal orders
by that criterion's recorded-cell Borda point. Pareto and explicit priorities
compare those same points inside one method category. Frozen
benchmark composite numbers stay on the row. Integrated Score is not a weight or a tie-break.
Library size selects measured or interpolated runtime and memory.
"""

from __future__ import annotations

import re
from typing import Any

from .benchmark import BenchmarkData, normalize_depth
from .catalog import BenchmarkCatalog
from .data_profile import build_data_profile
from .depth_match import calibrate_depth, canonical_cell_line
from .experience import recorded
from .method_config import resolve_method_config
from .motif_strategy import split_recommendations, strategy_bucket, strategy_matches
from .preference_score import (
    PREFERENCE_LIMIT,
    mean_record_percentiles,
    preference_buckets,
    preset_weights,
    rank_group,
    resolve_preference,
    weights_for_axes,
    weights_for_goal,
)
from .registry import assay_family, caller_supports, normalize_assay
from .resource_engine.integration import estimate_resources_unified, stamp_published_fallback
from .resource_estimate import describe_resource, estimate_resources, published_resource, unavailable_estimate

_GOAL_ALIAS = {
    "balanced": "integrated_score",
    "default": "integrated_score",
    "overall": "integrated_score",
    "integrated_score": "integrated_score",
    "integrated score": "integrated_score",
    "integrated-score": "integrated_score",
    "accuracy": "accuracy",
    "robustness": "robustness",
    "speed": "wall_hours",
    "runtime": "wall_hours",
    "memory": "peak_mem_gb",
    "mem": "peak_mem_gb",
    "accuracy_only": "accuracy",
    "accuracy-only": "accuracy",
    "robustness_only": "robustness",
    "robustness-only": "robustness",
    "speed_only": "wall_hours",
    "speed-only": "wall_hours",
    "memory_only": "peak_mem_gb",
    "memory-only": "peak_mem_gb",
}
_LABEL = {
    "integrated_score": "Integrated Score",
    "accuracy": "Accuracy",
    "per_tf_auprc": "Per-TF footprint AUPRC",
    "robustness": "Robustness",
    "scalability": "Scalability",
    "wall_hours": "Core time",
    "peak_mem_gb": "Peak memory",
}
_HIGHER = {"integrated_score", "accuracy", "per_tf_auprc", "robustness", "scalability"}
_SCIENTIFIC = ("integrated_score", "accuracy", "per_tf_auprc", "robustness", "scalability")
_LOSS_OK = {"integrated_score", "accuracy", "per_tf_auprc", "robustness"}
_SUPPORTED_OBJECTIVES = (
    "balanced, accuracy, accuracy_only, robustness, robustness_only, "
    "speed, speed_only, memory, and memory_only"
)
_CURVE_USED = {"exact_match", "compatible_nearest_match", "interpolatable", "out_of_range"}
_NOT_PLACED = {"unsupported_unit"}


def _coerce_bool(value: Any) -> bool | None:
    if isinstance(value, bool) or value is None:
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "available"}:
        return True
    if text in {"0", "false", "no", "n", "unavailable"}:
        return False
    return None


def _coerce_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def apply_recommendation_defaults(
    q_table_draft: dict[str, Any] | None,
    *,
    goal: str | None,
    compute: str | None,
    max_wall_hours: float | None,
    max_mem_gb: float | None,
    gpu_available: bool | None,
    objectives: list[str] | None,
    priorities: list[str] | None = None,
    tradeoffs_ok: bool | None = None,
    primary: str | None = None,
    secondary: str | None = None,
    acceptable_loss: float | None = None,
    scientific_objective: str | None = None,
    computational_priority: str | None = None,
    weight_accuracy: float | None = None,
    weight_robustness: float | None = None,
    weight_time: float | None = None,
    weight_memory: float | None = None,
) -> dict[str, Any]:
    """Fill omitted recommendation arguments from an optional Q-table draft dict.

    Used by unit tests that pass ``q_table_draft=``. The MCP ``recommend_caller``
    tool passes ``q_table_draft=None`` (no server-side draft store). Explicit
    tool arguments win. Omitted GPU and goal fields may be read from the draft
    when present. Nothing is filled with Integrated Score when the user has not chosen.
    """
    snapshot = q_table_draft or {}
    resources = snapshot.get("resources") if isinstance(snapshot.get("resources"), dict) else {}
    applied: dict[str, str] = {}
    preference_required = False
    if priorities is None and not objectives and goal is None:
        stored = snapshot.get("priorities")
        if stored:
            priorities = [str(item) for item in stored]
            applied["priorities"] = "q_table_draft.priorities"
    if tradeoffs_ok is None and snapshot.get("tradeoffs_ok") is not None:
        tradeoffs_ok = _coerce_bool(snapshot.get("tradeoffs_ok"))
        if tradeoffs_ok is not None:
            applied["tradeoffs_ok"] = "q_table_draft.tradeoffs_ok"
    if primary is None and snapshot.get("primary"):
        primary = str(snapshot["primary"])
        applied["primary"] = "q_table_draft.primary"
    if secondary is None and snapshot.get("secondary"):
        secondary = str(snapshot["secondary"])
        applied["secondary"] = "q_table_draft.secondary"
    if acceptable_loss is None and snapshot.get("acceptable_loss") is not None:
        acceptable_loss = _coerce_float(snapshot.get("acceptable_loss"))
        if acceptable_loss is not None:
            applied["acceptable_loss"] = "q_table_draft.acceptable_loss"
    if scientific_objective is None and snapshot.get("scientific_objective"):
        scientific_objective = str(snapshot["scientific_objective"])
        applied["scientific_objective"] = "q_table_draft.scientific_objective"
    if computational_priority is None and snapshot.get("computational_priority"):
        computational_priority = str(snapshot["computational_priority"])
        applied["computational_priority"] = "q_table_draft.computational_priority"
    weight_fields = {
        "weight_accuracy": weight_accuracy,
        "weight_robustness": weight_robustness,
        "weight_time": weight_time,
        "weight_memory": weight_memory,
    }
    for key, current in list(weight_fields.items()):
        if current is None and snapshot.get(key) is not None:
            parsed = _coerce_float(snapshot.get(key))
            if parsed is not None:
                weight_fields[key] = parsed
                applied[key] = f"q_table_draft.{key}"
    weight_accuracy = weight_fields["weight_accuracy"]
    weight_robustness = weight_fields["weight_robustness"]
    weight_time = weight_fields["weight_time"]
    weight_memory = weight_fields["weight_memory"]
    preference_note = ""
    has_preference = any(value not in (None, "") for value in (
        scientific_objective, computational_priority,
    )) or any(value is not None for value in (
        weight_accuracy, weight_robustness, weight_time, weight_memory,
    ))
    if acceptable_loss is not None and not secondary:
        preference_required = True
        preference_note = "An acceptable loss was given without a secondary objective."
        applied["goal"] = "missing_secondary"
    elif goal is None and not objectives and not priorities and not has_preference:
        priority = snapshot.get("priority")
        if priority not in (None, ""):
            goal = str(priority)
            applied["goal"] = "q_table_draft.priority"
        elif primary and acceptable_loss is None:
            goal = str(primary)
            applied["goal"] = "q_table_draft.primary"
        elif not (primary and secondary and acceptable_loss is not None):
            preference_required = True
            preference_note = "No objective was given."
            applied["goal"] = "missing"
    if gpu_available is None and "gpu_available" in resources:
        gpu_available = _coerce_bool(resources.get("gpu_available"))
        if gpu_available is not None:
            applied["gpu_available"] = "q_table_draft.resources"
    if max_wall_hours is None:
        parsed = _coerce_float(resources.get("max_wall_hours"))
        if parsed is not None:
            max_wall_hours = parsed
            applied["max_wall_hours"] = "q_table_draft.resources"
    if max_mem_gb is None:
        parsed = _coerce_float(resources.get("max_mem_gb"))
        if parsed is not None:
            max_mem_gb = parsed
            applied["max_mem_gb"] = "q_table_draft.resources"
    if compute in (None, "", "any") and gpu_available is False:
        compute = "cpu"
        applied["compute"] = "gpu_unavailable"
    return {
        "goal": goal,
        "compute": compute,
        "max_wall_hours": max_wall_hours,
        "max_mem_gb": max_mem_gb,
        "gpu_available": gpu_available,
        "objectives": objectives,
        "priorities": priorities,
        "tradeoffs_ok": tradeoffs_ok,
        "primary": primary,
        "secondary": secondary,
        "acceptable_loss": acceptable_loss,
        "preference_required": preference_required,
        "preference_note": preference_note,
        "defaults_applied": applied,
        "scientific_objective": scientific_objective,
        "computational_priority": computational_priority,
        "weight_accuracy": weight_accuracy,
        "weight_robustness": weight_robustness,
        "weight_time": weight_time,
        "weight_memory": weight_memory,
    }


def _named_tokens(*groups: Any) -> list[str]:
    tokens: list[str] = []
    for group in groups:
        if not group:
            continue
        values = group if isinstance(group, (list, tuple)) else [group]
        for item in values:
            for piece in re.split(r"[,+/]", str(item)):
                text = piece.strip()
                if text:
                    tokens.append(text)
    return tokens


def _resolve_cell_line(
    explicit: str | None,
    alignment: dict[str, Any] | None,
    draft_cell_line: str | None,
) -> dict[str, Any]:
    """Use an explicit line, file metadata, or Q-table draft. Disagreeing sources stay unresolved."""
    file_raw = None
    if isinstance(alignment, dict):
        file_raw = alignment.get("cell_line") or alignment.get("sample")
    sources: list[tuple[str, str | None, str]] = []
    if explicit not in (None, ""):
        sources.append(("user_supplied", canonical_cell_line(str(explicit)), str(explicit)))
    if file_raw not in (None, ""):
        sources.append(("file_metadata", canonical_cell_line(str(file_raw)), str(file_raw)))
    if explicit in (None, "") and draft_cell_line not in (None, ""):
        sources.append((
            "q_table_draft",
            canonical_cell_line(str(draft_cell_line)),
            str(draft_cell_line),
        ))
    recognized = [(origin, cell, raw) for origin, cell, raw in sources if cell]
    distinct = {cell for _, cell, _ in recognized}
    if len(distinct) > 1:
        listed = ", ".join(f"{origin}={raw}" for origin, _cell, raw in sources)
        return {
            "conflict": True,
            "cell_line": None,
            "cell_line_provenance": "conflict",
            "note": f"Cell-line sources disagree ({listed}). Neither curve was selected.",
        }
    if explicit not in (None, "") and canonical_cell_line(str(explicit)) is None:
        return {
            "conflict": False,
            "unrecognized": str(explicit),
            "cell_line": None,
            "cell_line_provenance": "user_supplied",
        }
    if recognized:
        origin, cell, _raw = recognized[0]
        return {
            "conflict": False,
            "cell_line": cell,
            "cell_line_provenance": origin,
        }
    return {"conflict": False, "cell_line": None, "cell_line_provenance": "missing"}


def _sample_scope_sentence(scope: Any) -> str:
    """Say which resource rows were used. Cell type does not select a different curve."""
    if not isinstance(scope, str) or not scope:
        return ""
    if scope == "all_recorded_samples" or scope.startswith("unmatched:"):
        return "Resource sample_scope is all recorded samples for this caller and assay."
    return f"Resource sample_scope is {scope}."


def _sample_scope_lines(records: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for row in records:
        text = _sample_scope_sentence(
            ((row.get("evidence") or {}).get("resource_estimate") or {}).get("sample_scope"))
        if text and text not in lines:
            lines.append(text)
    return lines


def _resource_sentence(depth_match: dict[str, Any], data_profile: dict[str, Any]) -> str:
    status = str(depth_match.get("status") or "")
    from .resource_engine.predict import engine_mode

    if (
        engine_mode() in {"fitted", "on"}
        and data_profile.get("complete")
        and status != "unsupported_unit"
    ):
        return (
            " Runtime and memory use the fitted scale model, including outside its training range."
            " That model does not depend on cell line."
            " The pooled resource table is used only when no fitted model exists."
        )
    if status in _CURVE_USED and depth_match.get("matched"):
        sentence = (
            " Runtime and memory use the counted library on the recorded depth curve"
            " and are benchmark-environment references."
        )
        if status == "exact_match":
            sentence += (
                " exact_match is a numerical match to the stored published approximation,"
                " not proof that this library is the frozen benchmark BAM."
            )
        return sentence
    if status == "partial_match":
        return (
            " Barcode count selected the cell-count depth. Per-cell depth was not calibrated."
            " Runtime and memory follow that cell-count fraction and are benchmark-environment references."
        )
    if status in _NOT_PLACED:
        return (
            " The input was not placed on a resource curve."
            " Runtime and memory stay on the published benchmark reference"
            " and were not estimated from this count."
        )
    if data_profile.get("complete"):
        return " The library count was not matched to a depth curve, so runtime and memory stay on the published reference."
    return " The library was not counted, so runtime and memory stay on the published reference."


def _plain_number(value: Any) -> str:
    number = _number(value)
    if number is None:
        return ""
    text = f"{number:.4f}".rstrip("0").rstrip(".")
    return text


def _lift_resources(row: dict[str, Any]) -> str:
    """Copy wall and memory onto the row. Return estimated, published_core, or recorded."""
    evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
    estimate = evidence.get("resource_estimate") if isinstance(evidence.get("resource_estimate"), dict) else {}
    wall_block = estimate.get("wall") if isinstance(estimate.get("wall"), dict) else {}
    mem_block = estimate.get("memory") if isinstance(estimate.get("memory"), dict) else {}
    wall_value = _number(wall_block.get("value"))
    mem_value = _number(mem_block.get("value"))
    from_block = wall_value is not None or mem_value is not None
    if wall_value is None:
        wall_value = _number(evidence.get("wall_hours"))
    if mem_value is None:
        mem_value = _number(evidence.get("peak_mem_gb"))
    if wall_value is None:
        wall_value = _number(evidence.get("benchmark_core_hours"))
        from_block = False
    if mem_value is None:
        mem_value = _number(evidence.get("benchmark_core_mem_gb"))
    provenance = str(wall_block.get("provenance") or mem_block.get("provenance") or "")
    label = str(wall_block.get("evidence") or mem_block.get("evidence") or "")
    estimated = from_block and (
        provenance == "resource_engine"
        or provenance in {
            "depth_curve_exact",
            "depth_curve_interpolated",
            "peak_downsampling_tier",
            "declared_depth",
        }
        or label in {"measured", "interpolated", "extrapolated"}
    )
    if estimated:
        basis = "estimated"
    elif label == "published_core" or str(evidence.get("resource_source") or "") in {
        "benchmark_core", "published_core",
    }:
        basis = "published_core"
    elif wall_value is not None or mem_value is not None:
        basis = "recorded"
    else:
        basis = ""
    if wall_value is not None:
        row["wall_hours"] = wall_value
    if mem_value is not None:
        row["peak_mem_gb"] = mem_value
    integrated_score = _number(row.get("integrated_score"))
    if integrated_score is None:
        integrated_score = _number(evidence.get("integrated_score"))
    if integrated_score is not None:
        row["integrated_score"] = integrated_score
    row["resource_basis"] = basis
    return basis


def comparison_markdown(rows: list[dict[str, Any]], *, title: str = "") -> str:
    """One row per caller. A cell with a number stays a number."""
    if not rows:
        return ""
    bases = [_lift_resources(row) for row in rows]
    present = [basis for basis in bases if basis]
    if present and all(basis == "estimated" for basis in present):
        wall_head, mem_head = "Estimated Core time", "Estimated peak memory"
    elif present and all(basis == "published_core" for basis in present):
        wall_head, mem_head = "Published Core time", "Published peak memory"
    else:
        wall_head, mem_head = "Core time", "Peak memory"
    lines = []
    if title:
        lines.append(title)
    lines.append(f"| Rank | Caller | Preference score | Integrated Score | {wall_head} | {mem_head} |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    from .method_identity import display_name as method_display_name

    for index, row in enumerate(rows, 1):
        score = _plain_number(row.get("preference_score"))
        wall = _plain_number(row.get("wall_hours"))
        memory = _plain_number(row.get("peak_mem_gb"))
        shown = row.get("display_name") or method_display_name(row.get("caller"))
        lines.append(
            "| {rank} | {caller} | {score} | {integrated_score} | {wall} | {memory} |".format(
                rank=row.get("category_rank") or index,
                caller=shown or "",
                score=score,
                integrated_score=_plain_number(row.get("integrated_score")),
                wall=f"{wall} h" if wall else "",
                memory=f"{memory} GiB" if memory else "",
            )
        )
    return "\n".join(lines)


def _attach_resource_rank_provenance(result: dict[str, Any], objective: str | None) -> None:
    """Record why this unfrozen ranking used these resource numbers.

    The mode stays out of a frozen plan fingerprint. A later process with a
    different mode can be compared with this record; it does not replace it.
    """
    from .resource_engine.predict import engine_mode, evidence_tier

    mode = engine_mode()
    tier = evidence_tier()
    column = str(objective or "")

    def one(row: dict[str, Any], rank: int) -> dict[str, Any]:
        evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
        estimate = evidence.get("resource_estimate") if isinstance(evidence.get("resource_estimate"), dict) else {}
        decision = estimate.get("resource_decision") if isinstance(estimate.get("resource_decision"), dict) else {}
        prefix = "runtime" if column == "wall_hours" else "memory" if column == "peak_mem_gb" else ""
        recorded_mode = str(decision.get("engine_mode") or "")
        request = result.get("request") if isinstance(result.get("request"), dict) else {}
        scale = decision.get("input_scale")
        unit = decision.get("input_unit")
        scale_source = "resource_decision" if scale not in (None, "") else ""
        if scale in (None, ""):
            for key, name in (
                ("n_reads", "reads"),
                ("n_fragments", "fragments"),
                ("n_barcodes", "barcodes"),
                ("n_cut_sites", "cut_sites"),
            ):
                if request.get(key) not in (None, ""):
                    scale = request.get(key)
                    unit = unit or name
                    scale_source = "request"
                    break
        ranking_value = (
            evidence.get(column) if column in {"wall_hours", "peak_mem_gb"}
            else row.get("preference_score") if column == "preference"
            else row.get("record_score")
        )
        return {
            "caller": row.get("caller"),
            "rank": rank,
            "ranking_objective": column,
            "ranking_value": ranking_value,
            "preference_score": row.get("preference_score"),
            "engine_mode": recorded_mode or mode,
            "engine_mode_source": "resource_decision" if recorded_mode else "process",
            "evidence_tier": decision.get("evidence_tier") or tier,
            "model_id": decision.get(f"{prefix}_model_id") if prefix else None,
            "model_version": decision.get(f"{prefix}_model_version") if prefix else None,
            "model_family": decision.get(f"{prefix}_model_family") if prefix else None,
            "runtime_model_id": decision.get("runtime_model_id"),
            "runtime_model_version": decision.get("runtime_model_version"),
            "runtime_model_family": decision.get("runtime_model_family"),
            "runtime_value": decision.get("runtime_value"),
            "runtime_source": decision.get("runtime_source"),
            "memory_model_id": decision.get("memory_model_id"),
            "memory_model_version": decision.get("memory_model_version"),
            "memory_model_family": decision.get("memory_model_family"),
            "memory_value": decision.get("memory_value"),
            "memory_source": decision.get("memory_source"),
            "input_scale": scale,
            "input_unit": unit,
            "input_scale_source": scale_source or decision.get("input_scale_source"),
            "profile_id": decision.get("profile_id"),
            "input_type": decision.get("input_type"),
            "estimate_source": decision.get(f"{prefix}_source") if prefix else evidence.get("resource_source"),
        }

    rows = list(result.get("recommendations") or [])
    if not rows:
        groups = result.get("strategy_groups") or {}
        if isinstance(groups, dict):
            for group_rows in groups.values():
                if isinstance(group_rows, list):
                    rows.extend(row for row in group_rows if isinstance(row, dict))
    if column == "preference":
        note = (
            "This order is a preference score. Estimated Core time and peak memory "
            "enter that score when their weights are positive. "
            "FOOTPRINT_RESOURCE_ENGINE_MODE can change those estimates and the order. "
            "Each caller records the mode, model identity, and input scale that produced "
            "its estimate. The mode is not written into a frozen plan fingerprint."
        )
    elif column in {"wall_hours", "peak_mem_gb"}:
        note = (
            "Estimated runtime or memory can reorder this list when "
            "FOOTPRINT_RESOURCE_ENGINE_MODE changes. The mode is recorded here "
            "and is not written into a frozen plan fingerprint."
        )
    else:
        note = "This order does not use the resource-engine estimate as its sort key."
    result["resource_rank_provenance"] = {
        "engine_mode": mode,
        "evidence_tier": tier,
        "ranking_objective": column,
        "affects_scientific_plan": False,
        "note": note,
        "callers": [one(row, index) for index, row in enumerate(rows, start=1)],
    }


def _stamp_comparison(result: dict[str, Any], grouped: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """Attach the full comparison. Explanation and note both carry the numbers."""
    sections: list[str] = []
    stamped: list[dict[str, Any]] = []
    if grouped:
        for name, rows in grouped.items():
            text = comparison_markdown(rows, title=str(name))
            if not text:
                continue
            sections.append(text)
            stamped.extend(rows)
            group = (result.get("preference_groups") or {}).get(name)
            if isinstance(group, dict):
                group["comparison_markdown"] = text
    else:
        rows = list(result.get("recommendations") or [])
        text = comparison_markdown(rows)
        if text:
            sections.append(text)
            stamped.extend(rows)
    if not sections:
        return result
    result["comparison_markdown"] = "\n\n".join(sections)
    bases = [row.get("resource_basis") for row in stamped if row.get("resource_basis")]
    preface = "Integrated Score, Core time, and peak memory on each row are recorded values. Keep a number when the cell has one. Do not write a dash."
    if bases and all(basis == "estimated" for basis in bases):
        preface += " The input scale is known. Core time and peak memory are estimates."
    scaled = [
        (row.get("evidence") or {}).get("motif_scale_note")
        for row in stamped
        if (row.get("evidence") or {}).get("motif_scale") not in (None, 1, 1.0)
    ]
    if scaled:
        preface += (
            " Core time is scaled from this motif count to that cell line's benchmark panel."
            " Peak memory stays the full-panel estimate: motifs are scanned one by one on the same signal, so the count does not scale the peak."
        )
        detail = next((note for note in scaled if note), "")
        if detail:
            preface += " " + str(detail) + "."
    block = preface + "\n\n" + result["comparison_markdown"]
    result["explanation"] = (str(result.get("explanation") or "") + "\n\n" + block).strip()
    result["note"] = (str(result.get("note") or "") + "\n\n" + block).strip()
    return result


def _parse_objectives(goal: str | None, objectives: list[str] | None) -> tuple[list[str], list[str]]:
    raw: list[str] = []
    if objectives:
        for item in objectives:
            raw.extend(re.split(r"[,+/]", str(item)))
    elif goal:
        raw.extend(re.split(r"[,+/]", str(goal)))
    mapped: list[str] = []
    unknown: list[str] = []
    for item in raw:
        key = item.strip().lower()
        if not key:
            continue
        column = _GOAL_ALIAS.get(key)
        if column is None:
            unknown.append(item.strip())
            continue
        if column not in mapped:
            mapped.append(column)
    return mapped, unknown


def _empty_evidence() -> dict[str, Any]:
    return {
        "integrated_score": None,
        "accuracy": None,
        "per_tf_auprc": None,
        "robustness": None,
        "scalability": None,
        "wall_hours": None,
        "peak_mem_gb": None,
        "f1_per_tf": None,
        "f1_source": None,
        "resource_source": None,
        "resource_depth": None,
        "resource_alias": None,
        "column_conflict": [],
        "overview_ran": None,
        "overview_conflict": None,
        "has_scientific": False,
    }


_GRID_FRACTION = {
    "5pct": 0.05,
    "10pct": 0.10,
    "25pct": 0.25,
    "50pct": 0.50,
    "100pct": 1.0,
}


def _grid_fraction(depth: str | None) -> float | None:
    if not depth:
        return None
    return _GRID_FRACTION.get(normalize_depth(depth) or "")


def _evidence_for(catalog: BenchmarkCatalog | None, caller: str,
                  assay: str, depth: str | None,
                  depth_match: dict[str, Any] | None = None,
                  cell_line: str | None = None,
                  access_reads: float | None = None,
                  scale_source: str | None = None) -> dict[str, Any]:
    """Composite science columns, plus a labeled resource estimate.

    Accuracy, Robustness, Scalability and Integrated Score stay on the benchmark composite row. They are not
    rewritten from a downsample. Runtime and memory follow the counted library
    when that match exists.
    """
    if catalog is None or not catalog.available:
        return _empty_evidence()
    base = catalog.benchmark_evidence(caller, assay, None)
    base["benchmark_rank_wall_hours"] = base.get("wall_hours")
    base["benchmark_rank_peak_mem_gb"] = base.get("peak_mem_gb")
    base["benchmark_rank_resource_source"] = base.get("resource_source") or "published_core"
    base["performance_evidence"] = "measured" if base.get("has_scientific") else "unavailable"
    base["performance_depth"] = "benchmark_integrated"
    base["performance_depth_adjusted"] = False
    pathway = (depth_match or {}).get("estimation_pathway")
    access_scale = access_reads if isinstance(access_reads, (int, float)) and not isinstance(access_reads, bool) and access_reads > 0 else None
    access_deaminase = caller == "ACCESS-ATAC" and assay_family(assay) == "deaminase"
    if pathway in {"unit_mismatch", "assay_mismatch", "missing_curve"} and not (
        access_deaminase and access_scale is not None
    ):
        note = str((depth_match or {}).get("note") or pathway)
        base["benchmark_core_hours"] = base.get("wall_hours")
        base["benchmark_core_mem_gb"] = base.get("peak_mem_gb")
        base["wall_hours"] = None
        base["peak_mem_gb"] = None
        base["resource_source"] = None
        estimate = stamp_published_fallback(
            unavailable_estimate(pathway, note, (depth_match or {}).get("benchmark_unit")),
            pathway,
            input_unit=(depth_match or {}).get("user_unit") or (depth_match or {}).get("counting_unit"),
            model_unit=(depth_match or {}).get("benchmark_unit"),
            scale_note=note,
        )
        decision = estimate.get("resource_decision")
        if pathway == "unit_mismatch" and isinstance(decision, dict):
            decision["runtime_published"] = base.get("benchmark_core_hours")
            decision["memory_published"] = base.get("benchmark_core_mem_gb")
            decision["runtime_value"] = None
            decision["memory_value"] = None
            decision["scale_note"] = (
                "The counted unit does not match the model unit, so the reads or "
                "cut-site table is an audit reference and is not the selected value."
            )
        base["resource_estimate"] = estimate
        return base
    if pathway == "peak_downsampling_tier" and depth:
        at_depth = catalog.benchmark_evidence(caller, assay, depth)
        tier = normalize_depth(depth)
        present = at_depth.get("wall_hours") is not None or at_depth.get("peak_mem_gb") is not None
        base["wall_hours"] = at_depth.get("wall_hours")
        base["peak_mem_gb"] = at_depth.get("peak_mem_gb")
        base["resource_source"] = at_depth.get("resource_source")
        base["resource_depth"] = tier
        estimate = published_resource(base, declared_depth=True) if present else unavailable_estimate(
            "missing_curve",
            f"No resource row for cut-site tier {tier}.",
            "cut_sites",
        )
        if present:
            estimate["provenance"] = "peak_downsampling_tier"
            estimate["downsampling_tier"] = tier
            estimate["depth_unit"] = "cut_sites"
            estimate["input_unit"] = "cut_sites"
            for block in (estimate["wall"], estimate["memory"]):
                if block.get("value") is None:
                    block["status"] = "unavailable"
                    block["provenance"] = "missing_curve"
                else:
                    block["status"] = "exact"
                    block["provenance"] = "peak_downsampling_tier"
                block["depth_unit"] = "cut_sites"
                block["downsampling_tier"] = tier
                block["note"] = (
                    f"Cut-site downsampling tier {tier}. "
                    "This is the recorded resource at that tier, not a read or fragment count. "
                    + str(block.get("note") or "")
                )
        base["resource_estimate"] = stamp_published_fallback(estimate, "recorded_depth_tier")
        return base
    matched = bool(depth_match and depth_match.get("matched") and depth_match.get("library_fraction"))
    fraction = float(depth_match["library_fraction"]) if matched else _grid_fraction(depth)
    given = str((depth_match or {}).get("given") or (depth_match or {}).get("user_unit") or "")
    counted = (depth_match or {}).get("count")
    if counted is None:
        counted = (depth_match or {}).get("user_count")
    n_reads = float(counted) if given == "reads" and counted is not None else None
    n_barcodes = float(counted) if given == "barcodes" and counted is not None else None
    n_cut_sites = float(counted) if given == "cut_sites" and counted is not None else None
    supplied_cut_sites = (
        n_cut_sites is not None
        and isinstance(n_cut_sites, (int, float))
        and not isinstance(n_cut_sites, bool)
        and n_cut_sites > 0
    )
    if access_deaminase:
        # Deaminase ACCESS-ATAC models are reads-only. A positive cut-site count
        # is kept as the user's scale evidence, but it is not converted into reads.
        # ATAC-seq and DNase-seq keep the bulk reads profile for that assay.
        if access_scale is None and supplied_cut_sites:
            note = (
                "ACCESS-ATAC resource models use reads. The supplied scale is "
                "cut_sites, so published reference values are audit-only."
            )
            base["benchmark_core_hours"] = base.get("wall_hours")
            base["benchmark_core_mem_gb"] = base.get("peak_mem_gb")
            estimate = stamp_published_fallback(
                published_resource(base, declared_depth=False),
                "unit_mismatch",
                input_unit="cut_sites",
                model_unit="reads",
                scale_note=note,
            )
            decision = estimate.get("resource_decision")
            if isinstance(decision, dict):
                decision["input_scale"] = float(n_cut_sites)
                decision["runtime_value"] = None
                decision["memory_value"] = None
                decision["scale_note"] = note
            # Ranking must not treat the published audit numbers as a fitted scale.
            base["wall_hours"] = None
            base["peak_mem_gb"] = None
            base["resource_source"] = None
            base["resource_estimate"] = estimate
            return base
        n_reads = access_scale
        n_cut_sites = None
        n_barcodes = None
        fraction = None
    if any(value is not None for value in (fraction, n_reads, n_barcodes, n_cut_sites)):
        estimate = estimate_resources_unified(
            catalog, caller, assay,
            library_fraction=fraction,
            cell_line=None,
            n_reads=n_reads,
            n_barcodes=n_barcodes,
            n_cut_sites=n_cut_sites,
            scale_source=scale_source,
        )
        if access_deaminase:
            _fill_access_published(estimate, catalog)
        global_estimate = estimate
        base["benchmark_core_hours"] = base.get("wall_hours")
        base["benchmark_core_mem_gb"] = base.get("peak_mem_gb")
        base["wall_hours"] = estimate["wall_hours"]
        base["peak_mem_gb"] = estimate["peak_mem_gb"]
        base["resource_source"] = (estimate.get("wall") or {}).get("evidence")
        base["resource_depth"] = (estimate.get("wall") or {}).get("depth") or (
            normalize_depth(depth) if depth else None)
        base["resource_estimate"] = estimate
        table_depth = normalize_depth(depth) if depth else None
        table = catalog.benchmark_evidence(caller, assay, table_depth) if table_depth else {}
        use_table = table.get("resource_source") == "resource_table"
        base["global_resource_reference"] = {
            "scope": "all_recorded_samples",
            "wall_hours": table.get("wall_hours") if use_table else global_estimate.get("wall_hours"),
            "peak_mem_gb": table.get("peak_mem_gb") if use_table else global_estimate.get("peak_mem_gb"),
            "samples": global_estimate.get("samples"),
            "source": "resource_table_median" if use_table else "all_sample_estimate",
            "note": (
                "Pooled resource-table value at this depth. "
                "Ranking uses an in-range fitted model when one exists."
            ),
        }
        return base
    # A positive scale that this caller never fed into estimate_resources_unified
    # is a unit mismatch, not a missing scale. Deaminase depth_match often stays
    # unsupported_unit even with no count; that alone must not become unit_mismatch.
    if supplied_cut_sites or (
        isinstance(n_reads, (int, float)) and not isinstance(n_reads, bool) and n_reads > 0
    ) or (
        isinstance(n_barcodes, (int, float)) and not isinstance(n_barcodes, bool) and n_barcodes > 0
    ):
        input_unit = (
            "cut_sites" if supplied_cut_sites
            else "reads" if n_reads is not None and n_reads > 0
            else "barcodes"
        )
        scale_value = n_cut_sites if supplied_cut_sites else (n_reads if input_unit == "reads" else n_barcodes)
        note = str((depth_match or {}).get("note") or "The counted unit does not match the model unit.")
        base["benchmark_core_hours"] = base.get("wall_hours")
        base["benchmark_core_mem_gb"] = base.get("peak_mem_gb")
        base["wall_hours"] = None
        base["peak_mem_gb"] = None
        base["resource_source"] = None
        estimate = stamp_published_fallback(
            unavailable_estimate("unit_mismatch", note, (depth_match or {}).get("benchmark_unit")),
            "unit_mismatch",
            input_unit=input_unit,
            model_unit=(depth_match or {}).get("benchmark_unit"),
            scale_note=note,
        )
        decision = estimate.get("resource_decision")
        if isinstance(decision, dict):
            decision["runtime_published"] = base.get("benchmark_core_hours")
            decision["memory_published"] = base.get("benchmark_core_mem_gb")
            if isinstance(scale_value, (int, float)) and not isinstance(scale_value, bool):
                decision["input_scale"] = float(scale_value)
            decision["runtime_value"] = None
            decision["memory_value"] = None
        base["resource_estimate"] = estimate
        return base
    if depth:
        at_depth = catalog.benchmark_evidence(caller, assay, depth)
        base["wall_hours"] = at_depth.get("wall_hours")
        base["peak_mem_gb"] = at_depth.get("peak_mem_gb")
        base["resource_source"] = at_depth.get("resource_source")
        base["resource_depth"] = at_depth.get("resource_depth")
        base["resource_alias"] = at_depth.get("resource_alias")
        base["resource_estimate"] = stamp_published_fallback(
            published_resource(base, declared_depth=True), "no_input_scale",
        )
        return base
    base["resource_estimate"] = stamp_published_fallback(
        published_resource(base, declared_depth=False), "no_input_scale",
    )
    return base


def _fill_access_published(estimate: dict[str, Any], catalog: BenchmarkCatalog) -> None:
    """Use the deaminase catalog value when ACCESS-ATAC has no reads curve.

    A fitted metric is left alone. A missing catalog value stays missing.
    """
    core = catalog.benchmark_evidence("ACCESS-ATAC", "deaminase", None)
    decision = estimate.get("resource_decision")
    if not isinstance(decision, dict):
        return
    for prefix, field, block_name in (
        ("runtime", "wall_hours", "wall"),
        ("memory", "peak_mem_gb", "memory"),
    ):
        if decision.get(f"{prefix}_source") == "fitted_curve":
            continue
        if estimate.get(field) is not None:
            continue
        published = core.get(field)
        if not isinstance(published, (int, float)) or isinstance(published, bool):
            continue
        estimate[field] = float(published)
        decision[f"{prefix}_source"] = "published_reference"
        decision[f"{prefix}_published"] = float(published)
        decision[f"{prefix}_value"] = float(published)
        if not decision.get(f"{prefix}_fallback_reason"):
            decision[f"{prefix}_fallback_reason"] = "no_fitted_model"
        block = estimate.get(block_name)
        if isinstance(block, dict):
            block["value"] = float(published)
            block["ranking_value"] = float(published)
            block["source"] = "published_reference"
            block["published_value"] = float(published)
            block["fallback_reason"] = decision.get(f"{prefix}_fallback_reason")


def _scale_motif_evidence(
    evidence: dict[str, Any],
    caller: str,
    cell_line: str | None,
    n_tfs: float | None,
) -> None:
    """Scale a motif-informed wall by this run's motifs over the benchmark panel.

    Peak memory stays at the fitted whole-panel value. Motifs are scanned on
    the same signal, so the count does not shrink the high-water mark.
    """
    from .step_eta import motif_wall_factor

    factor, note = motif_wall_factor(caller, n_tfs, cell_line)
    if note:
        evidence["motif_scale_note"] = note
    estimate = evidence.get("resource_estimate")
    decision = estimate.get("resource_decision") if isinstance(estimate, dict) else None
    before = evidence.get("wall_hours")
    adjustment = {
        "kind": "motif_panel",
        "factor": factor,
        "applies_to": "runtime",
        "memory_adjusted": False,
        "applied": abs(factor - 1.0) >= 1e-9,
        "note": note,
    }
    if isinstance(decision, dict):
        decision["runtime_before_adjustment"] = before if isinstance(before, (int, float)) else None
        decision["runtime_adjustment"] = adjustment
    if abs(factor - 1.0) < 1e-9:
        return
    if isinstance(before, (int, float)):
        evidence["wall_hours"] = float(before) * factor
    if isinstance(estimate, dict):
        block = estimate.get("wall")
        if isinstance(block, dict):
            for key in ("value", "ranking_value", "constraint_value"):
                if isinstance(block.get(key), (int, float)):
                    block[key] = float(block[key]) * factor
            if note:
                block["note"] = (str(block.get("note") or "") + " " + note).strip()
        if isinstance(decision, dict):
            decision["runtime_value"] = evidence.get("wall_hours")
    evidence["motif_scale"] = factor


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _integrated_score_table(catalog: BenchmarkCatalog | None, assay: str) -> tuple[dict[str, int], dict[str, float | None]]:
    """Integrated Score rank inside one motif cohort. Filtering does not renumber it.

    Motif-agnostic and motif-informed scores are separate tables. A caller is
    ranked only against the other callers in its cohort.
    """
    grouped: dict[str, dict[str, float | None]] = {}
    if catalog is None:
        return {}, {}
    for row in catalog.composite:
        if normalize_assay(str(row.get("assay") or "")) != assay:
            continue
        caller = str(row.get("caller") or "")
        if not caller:
            continue
        cohort = str(row.get("cohort") or "")
        values = grouped.setdefault(cohort, {})
        integrated_score = _number(row.get("integrated_score"))
        if caller not in values:
            values[caller] = integrated_score
            continue
        previous = values[caller]
        if previous is None or integrated_score is None or abs(previous - integrated_score) > 1e-9:
            values[caller] = None
    ranks: dict[str, int] = {}
    flat: dict[str, float | None] = {}
    for values in grouped.values():
        present = [(caller, value) for caller, value in values.items() if value is not None]
        present.sort(key=lambda item: -item[1])
        last: float | None = None
        rank = 0
        for index, (caller, value) in enumerate(present, start=1):
            if last is None or abs(value - last) > 1e-9:
                rank = index
                last = value
            ranks[caller] = rank
            flat[caller] = value
        for caller, value in values.items():
            flat.setdefault(caller, value)
    return ranks, flat


def _limit_block(evidence: dict[str, Any], kind: str) -> tuple[float | None, str, float | None]:
    """Return the hard-constraint value, its evidence label, and that same constraint.

    Ranking uses ``value``. A hard limit uses ``constraint_value``, which is the
    higher-depth endpoint when the ranking value was interpolated.
    """
    estimate = evidence.get("resource_estimate") or {}
    block = estimate.get("wall" if kind == "wall" else "memory") or {}
    label = str(block.get("evidence") or "")
    status = str(block.get("status") or "")
    fitted_outside = (
        (label == "extrapolated" or status == "extrapolated")
        and block.get("provenance") == "resource_engine"
    )
    if not fitted_outside and (label in {"extrapolated", "unavailable"} or status in {"extrapolated", "unavailable"}):
        return None, label or status or "unavailable", None
    constraint = _number(block.get("constraint_value"))
    if constraint is None:
        constraint = _number(block.get("limit_value"))
    if constraint is None and label in {"measured", "published_core", "interpolated"}:
        constraint = _number(block.get("value"))
    if constraint is None:
        return None, label or "unknown", None
    return constraint, label or "published_core", constraint


def _resource_reasons(evidence: dict[str, Any], max_wall_hours: float | None,
                      max_mem_gb: float | None) -> list[str]:
    reasons: list[str] = []
    checks = (
        ("wall", max_wall_hours, "max_wall_hours", "h"),
        ("memory", max_mem_gb, "max_mem_gb", "GiB"),
    )
    for kind, limit, label, unit in checks:
        if limit is None:
            continue
        constraint, evidence_type, _upper = _limit_block(evidence, kind)
        if evidence_type == "extrapolated" and constraint is None:
            reasons.append(f"{kind} is extrapolated; cannot satisfy {label} {limit}")
            continue
        if evidence_type in {"unavailable", "unknown"} or constraint is None:
            reasons.append(f"{kind} is unknown; cannot satisfy {label} {limit}")
            continue
        if constraint > limit:
            reasons.append(
                f"constraint {kind} {constraint} {unit} exceeds {label} {limit}")
    return reasons


def _state(evidence: dict[str, Any]) -> str:
    missing = [key for key in (*_SCIENTIFIC, "wall_hours", "peak_mem_gb")
               if _number(evidence.get(key)) is None]
    if not evidence.get("has_scientific") and _number(evidence.get("wall_hours")) is None and _number(evidence.get("peak_mem_gb")) is None:
        return "benchmark_result_unavailable"
    if missing:
        return "benchmark_measured_partial"
    return "benchmark_measured_complete"


def _has_column(evidence: dict[str, Any], column: str) -> bool:
    return _number(evidence.get(column)) is not None


def _column_ready(evidence: dict[str, Any], column: str) -> bool:
    """Extrapolated runtime or memory is not a ranking value."""
    if column in {"wall_hours", "peak_mem_gb"}:
        block_name = "wall" if column == "wall_hours" else "memory"
        block = (evidence.get("resource_estimate") or {}).get(block_name) or {}
        if block.get("evidence") == "extrapolated" and block.get("provenance") != "resource_engine":
            return False
    return _has_column(evidence, column)


_CURRENT_TASK_UNAVAILABLE = (
    "Ranking source: frozen Benchmark evidence. "
    "Current-task runtime: unavailable. Current-task memory: unavailable. "
    "The current task has no actual input scale or matching fitted model, "
    "so its runtime and memory cannot be estimated. "
    "This rank is frozen Benchmark evidence, not a prediction of this task's runtime or memory."
)


def _current_task_resource(evidence: dict[str, Any]) -> dict[str, Any]:
    """Separate the fitted task estimate from the frozen ranking columns."""
    decision = (evidence.get("resource_estimate") or {}).get("resource_decision") or {}

    def one(prefix: str) -> dict[str, Any]:
        source = str(decision.get(f"{prefix}_source") or "")
        value = decision.get(f"{prefix}_value")
        if source == "fitted_curve" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return {"status": "available", "value": float(value), "source": source}
        reason = str(decision.get(f"{prefix}_fallback_reason") or "") or "no_fitted_caller_model"
        return {"status": "unavailable", "value": None, "source": source or "unavailable", "reason": reason}

    runtime = one("runtime")
    memory = one("memory")
    both_missing = runtime["status"] != "available" and memory["status"] != "available"
    return {
        "ranking_source": "frozen_benchmark_evidence",
        "runtime": runtime,
        "memory": memory,
        "explanation": _CURRENT_TASK_UNAVAILABLE if both_missing else "",
    }


_RECORD_GROUP = {
    "accuracy": "accuracy",
    "robustness": "robustness",
    "wall_hours": "time",
    "peak_mem_gb": "memory",
}


def _record_decision_maps(rows: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Record-cell percentiles for columns where every candidate has those cells.

    A missing map means that column still uses its published number. A present
    map is already oriented so a larger percentile is better.
    """
    maps: dict[str, dict[str, float]] = {}
    for column, group in _RECORD_GROUP.items():
        recorded = mean_record_percentiles(rows, group)
        if recorded and all(row["caller"] in recorded for row in rows):
            maps[column] = recorded
    return maps


def _axis_value(row: dict[str, Any], column: str,
                maps: dict[str, dict[str, float]]) -> float | None:
    recorded = maps.get(column)
    if recorded is not None:
        return recorded[row["caller"]]
    return _number(row["evidence"].get(column))


def _axis_higher(column: str, maps: dict[str, dict[str, float]]) -> bool:
    if column in maps:
        return True
    return column in _HIGHER


def _dominates(left: dict[str, Any], right: dict[str, Any], columns: list[str],
               maps: dict[str, dict[str, float]] | None = None) -> bool:
    maps = maps or {}
    better = False
    for column in columns:
        lv = _axis_value(left, column, maps)
        rv = _axis_value(right, column, maps)
        if lv is None or rv is None:
            return False
        higher = _axis_higher(column, maps)
        if higher and lv < rv:
            return False
        if not higher and lv > rv:
            return False
        if lv != rv:
            better = True
    return better


def _pareto(rows: list[dict[str, Any]], columns: list[str]) -> list[dict[str, Any]]:
    maps = _record_decision_maps(rows)
    front = []
    for row in rows:
        if any(_dominates(other, row, columns, maps) for other in rows if other is not row):
            continue
        front.append(row)
    if maps and all(column in maps for column in columns):
        front.sort(key=lambda row: row["caller"])
    else:
        front.sort(key=lambda row: row.get("integrated_score_rank") or 10**9)
    return front


def _sort_priority(rows: list[dict[str, Any]], columns: list[str]) -> list[dict[str, Any]]:
    """Sort by the first priority, then later columns only when earlier values tie."""
    maps = _record_decision_maps(rows)
    ordered = list(rows)
    for column in reversed(columns):
        higher = _axis_higher(column, maps)

        def key(row: dict[str, Any], column: str = column, higher: bool = higher,
                 maps: dict[str, dict[str, float]] = maps) -> tuple[int, float]:
            value = _axis_value(row, column, maps)
            if value is None:
                return (1, 0.0)
            return (0, -value if higher else value)

        ordered.sort(key=key)
    primary = columns[0] if columns else ""
    if primary in maps:
        for row in ordered:
            row["record_score"] = round(maps[primary][row["caller"]], 4)
    return ordered


def _priority_leader(rows: list[dict[str, Any]], columns: list[str]) -> tuple[str | None, list[str]]:
    if not rows:
        return None, []
    maps = _record_decision_maps(rows)
    first = rows[0]
    tied = [first["caller"]]
    for row in rows[1:]:
        if any(
            _axis_value(row, column, maps) != _axis_value(first, column, maps)
            for column in columns
        ):
            break
        tied.append(row["caller"])
    if len(tied) == 1:
        return tied[0], tied
    return None, tied


def _sort_rows(rows: list[dict[str, Any]], column: str) -> list[dict[str, Any]]:
    group = {
        "accuracy": "accuracy",
        "robustness": "robustness",
        "wall_hours": "time",
        "peak_mem_gb": "memory",
    }.get(column)
    recorded = mean_record_percentiles(rows, group) if group else {}
    if recorded and all(row["caller"] in recorded for row in rows):
        ordered = sorted(rows, key=lambda row: row["caller"])
        ordered.sort(key=lambda row: recorded[row["caller"]], reverse=True)
        for row in ordered:
            row["record_score"] = round(recorded[row["caller"]], 4)
        return ordered
    higher = column in _HIGHER

    def primary(row: dict[str, Any]) -> float:
        value = _number(row["evidence"].get(column))
        if value is None:
            return float("-inf")
        return value if higher else -value

    ordered = sorted(rows, key=lambda row: row.get("integrated_score_rank") or 10**9)
    ordered.sort(key=primary, reverse=True)
    return ordered


def _parameters(name: str) -> dict[str, Any]:
    try:
        return resolve_method_config(name)["values"]
    except (KeyError, ValueError):
        return {}


def _reasons(info: dict[str, Any], assay: str, evidence: dict[str, Any],
             rank: int | None, columns: list[str]) -> list[str]:
    out = [f"Supports {assay}."]
    integrated_score = _number(evidence.get("integrated_score"))
    if integrated_score is not None:
        rank_text = f", frozen-table rank {rank}" if rank else ""
        out.append(f"Integrated Score {integrated_score}{rank_text}.")
        out.append(
            "Accuracy {accuracy}, Robustness {robustness}, Scalability {scalability}.".format(
                accuracy=evidence.get("accuracy"),
                robustness=evidence.get("robustness"),
                scalability=evidence.get("scalability"),
            ))
    for column in columns:
        if column == "integrated_score":
            continue
        value = _number(evidence.get(column))
        if value is None:
            out.append(f"{_LABEL[column]} is missing.")
            continue
        unit = " h" if column == "wall_hours" else (" GiB" if column == "peak_mem_gb" else "")
        out.append(f"{_LABEL[column]} {value}{unit}.")
    if evidence.get("overview_conflict"):
        out.append(str(evidence["overview_conflict"]) + ".")
    if evidence.get("column_conflict"):
        out.append("Frozen rows disagree on "
                   + ", ".join(evidence["column_conflict"])
                   + "; those columns were left unset.")
    maturity = info.get("maturity")
    if maturity:
        out.append(f"Registry maturity is {maturity} and is not part of the benchmark order.")
    if info.get("compute") == "gpu":
        out.append("Registry compute is GPU. That is an execution constraint, not an accuracy result.")
    if evidence.get("f1_source") == "evaluate" and _number(evidence.get("f1_per_tf")) is not None:
        out.append(
            f"Evaluate F1 per TF is {evidence['f1_per_tf']} and is not the benchmark Accuracy column.")
    return out


def _leader(rows: list[dict[str, Any]], column: str) -> tuple[str | None, list[str]]:
    if not rows:
        return None, []
    if rows[0].get("record_score") is not None:
        best = rows[0]["record_score"]
        tied = []
        for row in rows:
            if row.get("record_score") != best:
                break
            tied.append(row["caller"])
        if len(tied) == 1:
            return tied[0], tied
        return None, tied
    higher = column in _HIGHER
    best = _number(rows[0]["evidence"].get(column))
    tied = []
    for row in rows:
        value = _number(row["evidence"].get(column))
        if best is None or value is None or abs(value - best) > 1e-9:
            break
        tied.append(row["caller"])
    if len(tied) == 1:
        return tied[0], tied
    return None, tied


def _rows_use_records(rows: list[dict[str, Any]], weights: dict[str, float]) -> bool:
    needed = [name for name, weight in weights.items() if weight > 0]
    if not rows or not needed:
        return False
    return all(
        (row.get("preference_evidence") or {}).get(name) == "benchmark_records"
        for row in rows
        for name in needed
    )


def _preference_formula(groups: dict[str, Any]) -> str:
    """Name the values that were actually weighted."""
    rows = []
    for group in groups.values():
        rows.extend(group.get("recommendations") or [])
    if rows and all(
        (row.get("preference_evidence") or {}).get(name) == "benchmark_records"
        for row in rows
        for name in ("accuracy", "robustness", "time", "memory")
        if (row.get("preference_evidence") or {}).get(name)
    ):
        return (
            "w_accuracy*mean_borda(accuracy records)"
            " + w_robustness*mean_borda(robustness records)"
            " + w_time*time_borda + w_memory*memory_borda"
        )
    return (
        "w_accuracy*borda(published accuracy)"
        " + w_robustness*borda(published robustness)"
        " + w_time*borda(published time)"
        " + w_memory*borda(published memory)"
    )


def _tradeoff(rows: list[dict[str, Any]], columns: list[str]) -> list[str]:
    from .method_identity import display_name as method_display_name

    lines = []
    for row in rows:
        bits = [row.get("display_name") or method_display_name(row.get("caller"))]
        for column in columns:
            bits.append(f"{_LABEL[column]} {row['evidence'].get(column)}")
        bits.append(f"Integrated Score {row['evidence'].get('integrated_score')} rank {row.get('integrated_score_rank')}")
        lines.append(", ".join(bits))
    return lines


def apply_profile(profile: dict[str, Any] | None, *, assay: str,
                  depth: str | None) -> tuple[str, str | None, list[str], str | None]:
    """Let a measured input profile override the declared assay/depth.

    The fourth value is ``peak_downsampling_tier`` when depth came from
    cuts per peak base. That tier is not a read or fragment count.
    """
    notes: list[str] = []
    pathway = None
    if not profile:
        return assay, depth, notes, pathway

    aln = profile.get("alignment") or {}
    meas = profile.get("depth") or {}

    if meas.get("bucket") and meas.get("cuts_per_peak_bp") is not None:
        if depth and normalize_depth(depth) != normalize_depth(meas["bucket"]):
            notes.append(
                f"depth was given as '{depth}' but cut sites measure "
                f"{meas['cuts_per_peak_bp']} cuts per peak base, tier '{meas['bucket']}'. "
                f"That tier is not a read or fragment count. {meas.get('rationale','')}".strip())
        elif not depth:
            notes.append(
                f"cut-site depth tier is '{meas['bucket']}' "
                f"({meas.get('rationale','')}). This tier is not a read or fragment count.".strip())
        depth = meas["bucket"]
        pathway = "peak_downsampling_tier"

    if aln.get("pre_shifted"):
        notes.append(f"input is a fragments file whose coordinates already carry the "
                     f"{aln['pre_shifted']} correction — pass pre_shifted='{aln['pre_shifted']}' "
                     f"to prepare_run so no caller shifts it twice.")

    for issue in profile.get("issues", []):
        if issue.get("field") == "assay":
            notes.append(f"ASSAY MISMATCH: {issue['message']}")
        elif issue.get("severity") == "error":
            notes.append(f"BLOCKING: {issue['message']}")

    if aln.get("paired_end") is False:
        notes.append("library is single-end: paired-end modes in RGT-HINT/TOBIAS and any "
                     "fragment-length method are unavailable.")
    return assay, depth, notes, pathway


def recommend(
    registry: dict[str, dict[str, Any]],
    benchmark: BenchmarkData,
    *,
    assay: str,
    depth: str | None = None,
    speed: str | None = None,
    compute: str | None = None,
    goal: str | None = None,
    top_k: int = 5,
    include_blocked: bool = False,
    profile: dict[str, Any] | None = None,
    catalog: BenchmarkCatalog | None = None,
    max_wall_hours: float | None = None,
    max_mem_gb: float | None = None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    n_tfs: float | None = None,
    strategy: str | None = None,
    include_custom: bool = False,
    gpu_available: bool | None = None,
    objectives: list[str] | None = None,
    priorities: list[str] | None = None,
    tradeoffs_ok: bool | None = None,
    comparison: str | None = None,
    primary: str | None = None,
    secondary: str | None = None,
    acceptable_loss: float | None = None,
    q_table_draft: dict[str, Any] | None = None,
    cell_line: str | None = None,
    scientific_objective: str | None = None,
    computational_priority: str | None = None,
    weight_accuracy: float | None = None,
    weight_robustness: float | None = None,
    weight_time: float | None = None,
    weight_memory: float | None = None,
) -> dict[str, Any]:
    """Return benchmark-column recommendations, or a preference score when requested."""
    resolved = apply_recommendation_defaults(
        q_table_draft, goal=goal, compute=compute, max_wall_hours=max_wall_hours,
        max_mem_gb=max_mem_gb, gpu_available=gpu_available, objectives=objectives,
        priorities=priorities, tradeoffs_ok=tradeoffs_ok, primary=primary,
        secondary=secondary, acceptable_loss=acceptable_loss,
        scientific_objective=scientific_objective,
        computational_priority=computational_priority,
        weight_accuracy=weight_accuracy, weight_robustness=weight_robustness,
        weight_time=weight_time, weight_memory=weight_memory)
    goal = resolved["goal"]
    compute = resolved["compute"]
    max_wall_hours = resolved["max_wall_hours"]
    max_mem_gb = resolved["max_mem_gb"]
    gpu_available = resolved["gpu_available"]
    objectives = resolved["objectives"]
    priorities = resolved["priorities"]
    tradeoffs_ok = resolved["tradeoffs_ok"]
    primary = resolved["primary"]
    secondary = resolved["secondary"]
    acceptable_loss = resolved["acceptable_loss"]
    preference_required = resolved["preference_required"]
    preference_note = resolved["preference_note"]
    defaults_applied = resolved["defaults_applied"]
    scientific_objective = resolved["scientific_objective"]
    computational_priority = resolved["computational_priority"]
    weight_accuracy = resolved["weight_accuracy"]
    weight_robustness = resolved["weight_robustness"]
    weight_time = resolved["weight_time"]
    weight_memory = resolved["weight_memory"]

    assay, depth, profile_notes, depth_pathway = apply_profile(profile, assay=assay, depth=depth)
    from .demo_packages import active_demo_compute
    demo = active_demo_compute() or {}
    if demo and normalize_assay(str(demo.get("assay") or "")) == normalize_assay(assay or ""):
        if n_reads is None and n_fragments is None and n_barcodes is None:
            n_reads = _number(demo.get("n_reads"))
            n_fragments = _number(demo.get("n_fragments"))
            n_barcodes = _number(demo.get("n_barcodes"))
        if n_tfs is None:
            n_tfs = _number(demo.get("n_tfs"))
    alignment = (profile or {}).get("alignment") if profile else None
    data_profile = build_data_profile(
        assay=assay, n_reads=n_reads, n_fragments=n_fragments, n_barcodes=n_barcodes,
        alignment=alignment)
    n_reads = data_profile["n_reads"]
    n_fragments = data_profile["n_fragments"]
    n_barcodes = data_profile["n_barcodes"]
    profile_notes.extend(data_profile["notes"])
    resolved_cell = _resolve_cell_line(
        cell_line, alignment if isinstance(alignment, dict) else None,
        None if q_table_draft is None else q_table_draft.get("cell_line"))
    paired = data_profile.get("paired_end") if isinstance(data_profile.get("paired_end"), bool) else None
    counting_unit = data_profile.get("counting_unit")
    read_provenance = data_profile["provenance"].get("n_reads")
    if resolved_cell.get("conflict"):
        probe = calibrate_depth(
            assay, n_reads=n_reads, n_fragments=n_fragments, n_barcodes=n_barcodes,
            paired_end=paired, read_provenance=read_provenance,
            counting_unit=counting_unit, cell_line=None)
        depth_match = dict(probe)
        depth_match["note"] = f"{probe.get('note', '')} {resolved_cell['note']}".strip()
        if probe.get("status") != "unsupported_unit":
            depth_match["matched"] = False
            depth_match["status"] = "cell_line_conflict"
            depth_match["cell_line"] = None
        depth_match["cell_line_provenance"] = "conflict"
    else:
        depth_match = calibrate_depth(
            assay, n_reads=n_reads, n_fragments=n_fragments, n_barcodes=n_barcodes,
            paired_end=paired, read_provenance=read_provenance,
            counting_unit=counting_unit,
            cell_line=resolved_cell.get("unrecognized") or resolved_cell.get("cell_line"))
        depth_match["cell_line_provenance"] = resolved_cell.get("cell_line_provenance")
    def _positive_scale(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0

    # Non-positive counts are not a usable scale. Treating them as supplied would
    # flip deaminase depth_match onto unit_mismatch and mislabel no_input_scale.
    supplied_count = any(
        _positive_scale(value) for value in (n_reads, n_fragments, n_barcodes, n_cut_sites)
    )
    if (
        n_cut_sites is not None
        and n_cut_sites > 0
        and assay_family(assay) == "deaminase"
        and not depth_match.get("matched")
    ):
        depth_match = dict(depth_match)
        depth_match["estimation_pathway"] = "model_scale"
        depth_match["given"] = "cut_sites"
        depth_match["user_unit"] = "cut_sites"
        depth_match["count"] = float(n_cut_sites)
        depth_match["user_count"] = float(n_cut_sites)
        depth_match["input_unit"] = "cut_sites"
    blocked_provenance = depth_match.get("provenance")
    incompatible_file_unit = counting_unit in {
        "alignments", "paired_alignment_records", "mapped_alignment_records", "fragments",
    }
    if (
        (supplied_count or incompatible_file_unit)
        and blocked_provenance == "unit_mismatch"
        and depth_pathway != "peak_downsampling_tier"
        and depth_match.get("estimation_pathway") != "model_scale"
    ):
        depth_match["estimation_pathway"] = blocked_provenance
        depth_match["input_unit"] = depth_match.get("user_unit") or counting_unit
    elif (
        depth_pathway == "peak_downsampling_tier"
        and not depth_match.get("matched")
        and depth_match.get("estimation_pathway") != "model_scale"
    ):
        depth_match["estimation_pathway"] = "peak_downsampling_tier"
        depth_match["input_unit"] = "cut_sites"
        depth_match["downsampling_tier"] = normalize_depth(depth)
    if depth_match.get("matched"):
        if depth and normalize_depth(depth) != depth_match["depth"]:
            profile_notes.append(
                f"declared depth '{depth}' is a benchmark percentage. "
                + depth_match["note"])
        else:
            profile_notes.append(depth_match["note"])
        depth = depth_match["depth"]
    elif depth_match.get("note") and (n_reads or n_fragments or n_barcodes):
        profile_notes.append(depth_match["note"])
    data_profile["depth_label"] = depth_match.get("depth")
    data_profile["library_fraction"] = depth_match.get("library_fraction")
    data_profile["reference_cell_line"] = depth_match.get("cell_line")
    if not data_profile["complete"]:
        profile_notes.append(
            "Library size is incomplete, so runtime and memory stay on the published reference.")
    canon_assay = assay_family(assay)
    canon_depth = normalize_depth(depth)
    resource_cell = None
    if not depth_match.get("matched"):
        resource_cell = resolved_cell.get("cell_line") or resolved_cell.get("unrecognized")
    compute_filter = None if compute in (None, "any", "") else str(compute).lower()
    tolerance_mode = False
    if priorities:
        columns, unknown_goals = _parse_objectives(None, priorities)
    elif acceptable_loss is not None and primary and secondary:
        primary_cols, unknown_primary = _parse_objectives(primary, None)
        secondary_cols, unknown_secondary = _parse_objectives(secondary, None)
        unknown_goals = unknown_primary + unknown_secondary
        if (
            len(primary_cols) == 1 and primary_cols[0] in _LOSS_OK
            and len(secondary_cols) == 1
        ):
            columns = [primary_cols[0], secondary_cols[0]]
            tolerance_mode = True
        else:
            columns = []
            preference_required = True
            preference_note = (
                "An acceptable loss applies only to Integrated Score, Accuracy, Per-TF footprint AUPRC, "
                "or Robustness, with one secondary column."
            )
    else:
        columns, unknown_goals = _parse_objectives(goal, objectives)
    preference_plan = resolve_preference(
        scientific_objective=scientific_objective,
        computational_priority=computational_priority,
        weight_accuracy=weight_accuracy,
        weight_robustness=weight_robustness,
        weight_time=weight_time,
        weight_memory=weight_memory,
    )
    preference_mode = preference_plan["mode"] == "active"
    if not columns and preference_plan["mode"] == "inactive":
        preference_required = True
    named_unknown = [item for item in unknown_goals if any(ch.isalpha() for ch in item)]
    invalid_tokens = [item for item in unknown_goals if not any(ch.isalpha() for ch in item)]
    blank_goal = isinstance(goal, str) and not goal.strip() and not objectives and not priorities
    if preference_plan["mode"] == "invalid":
        objective_status = "invalid"
        preference_required = False
        preference_note = preference_plan["note"]
    elif preference_plan["mode"] == "needs_input":
        objective_status = "missing"
        preference_required = True
        preference_note = preference_plan["note"]
    elif preference_mode:
        objective_status = "supported"
        preference_required = False
    elif named_unknown and not columns:
        objective_status = "unsupported"
        preference_required = False
        preference_note = (
            "Unsupported objective: " + ", ".join(named_unknown)
            + f". Supported objectives are {_SUPPORTED_OBJECTIVES}. Integrated Score was not used."
        )
    elif preference_note.startswith("An acceptable loss"):
        objective_status = "invalid"
    elif invalid_tokens or blank_goal:
        objective_status = "invalid"
        preference_required = False
        preference_note = (
            "The objective value is not a usable name. "
            f"Supported objectives are {_SUPPORTED_OBJECTIVES}."
        )
    elif not columns:
        objective_status = "missing"
    else:
        objective_status = "supported"
    comparison_key = str(comparison or "").strip().lower().replace("-", "_").replace(" ", "_")
    explicit_pareto = comparison_key in {"pareto", "non_dominated", "nondominated"} or (
        tradeoffs_ok is True and comparison_key not in {"lexicographic", "lex", "priority", "tiebreak", "tie_break"}
    )
    explicit_lex = comparison_key in {"lexicographic", "lex", "priority", "tiebreak", "tie_break"}
    lexicographic = explicit_lex and len(columns) > 1 and not tolerance_mode
    pareto = explicit_pareto and not lexicographic and len(columns) > 1 and not tolerance_mode
    objective = (
        "tolerance" if tolerance_mode else
        "pareto" if pareto else
        "priority" if lexicographic else
        (columns[0] if columns else None)
    )
    goal_weight = None
    axis_weights = None
    if (
        not preference_mode
        and not pareto
        and not lexicographic
        and not tolerance_mode
        and len(columns) == 1
    ):
        goal_weight = weights_for_goal(goal) or weights_for_goal(columns[0])
    elif (
        not preference_mode
        and not pareto
        and not lexicographic
        and not tolerance_mode
        and len(columns) > 1
    ):
        preset_name, axis_weights = weights_for_axes(columns, ordered=bool(priorities))
        preference_plan = {
            "mode": "active",
            "weights": axis_weights,
            "preset": preset_name,
            "metric_filters": {},
            "note": (
                "Named axes use preference weights. "
                "The first priority has weight 0.70 when an order was given; "
                "an unordered list shares the weight equally. "
                "Pareto and lexicographic comparison run only when comparison requests them."
            ),
            "scientific_objective": None,
            "computational_priority": None,
            "exploration": False,
        }
        preference_mode = True
        objective_status = "supported"
        preference_required = False
        objective = "preference"
    if goal_weight is not None:
        preset_name, goal_weights, metric_filters = goal_weight
        preference_plan = {
            "mode": "active",
            "weights": goal_weights,
            "preset": preset_name,
            "metric_filters": metric_filters,
            "note": (
                "Single goal mapped onto the shared weight table. "
                "Motif families are scored separately."
            ),
            "scientific_objective": None,
            "computational_priority": None,
            "exploration": False,
        }
        preference_mode = True
        objective_status = "supported"
        preference_required = False
        objective = "preference"
    if preference_mode:
        objective = "preference"
    strategy_filter = (strategy or "").strip().lower() or None
    if strategy_filter == "any":
        strategy_filter = None

    use_catalog = catalog is not None and catalog.available
    ranks, table_integrated_score = _integrated_score_table(catalog if use_catalog else None, canon_assay)

    def request_payload() -> dict[str, Any]:
        return {
            "assay": canon_assay, "depth": canon_depth, "speed": speed or "any",
            "compute": compute or "any", "goal": goal, "objectives": columns,
            "priorities": priorities, "tradeoffs_ok": tradeoffs_ok,
            "max_wall_hours": max_wall_hours, "max_mem_gb": max_mem_gb,
            "gpu_available": gpu_available,
            "n_reads": n_reads, "n_fragments": n_fragments, "n_barcodes": n_barcodes,
            "n_cut_sites": n_cut_sites,
            "cell_line": depth_match.get("cell_line"),
            "strategy": strategy_filter or strategy or "any",
        }

    def finish(recommendations: list[dict[str, Any]], excluded: list[dict[str, Any]],
               unmeasured: list[dict[str, Any]], partial: list[dict[str, Any]],
               note: str, suggested: str | None, tied: list[str],
               tradeoffs: list[str]) -> dict[str, Any]:
        groups = split_recommendations(recommendations, top_k=top_k)
        for key in ("motif-agnostic", "motif-informed"):
            groups.setdefault(key, [])
        shown = recommendations[:top_k]
        if tied and len(tied) > top_k:
            tied_rows = [row for row in recommendations if row["caller"] in tied]
            shown = tied_rows
        return {
            "request": request_payload(),
            "depth_match": depth_match,
            "measured": bool(use_catalog and table_integrated_score),
            "ordering": objective,
            "defaults_applied": defaults_applied,
            "strategy_groups": groups,
            "motif_strategy_required": False,
            "excluded": excluded,
            "unmeasured": unmeasured,
            "partial_evidence": partial,
            "tied_callers": tied,
            "tradeoffs": tradeoffs,
            "request_from_data": bool(profile) or bool(data_profile.get("counted_from_file")),
            "data_profile": data_profile,
            "preference_required": preference_required,
            "objective_status": objective_status,
            "input_findings": profile_notes,
            "recommendations": shown,
            "suggested_caller": suggested,
            "fastest_caller": _fastest(recommendations + partial),
            "lowest_memory_caller": _lowest_memory(recommendations + partial),
            "note": note,
            "explanation": _explanation(
                suggested, tied, objective, columns, shown, excluded, canon_assay, ranks,
                preference_required=preference_required, objective_status=objective_status,
                depth_match=depth_match, preference_note=preference_note,
                partial=partial, n_ranked=len(recommendations),
                n_unmeasured=len(unmeasured)),
            "benchmark_source": getattr(catalog, "path", "") if use_catalog else benchmark.path,
            "next": (
                "Present recommendations in this order. Do not re-rank them. "
                "Ask the user to confirm a caller before prepare_run. "
                "If suggested_caller is null, report the tie or the empty set "
                "and ask which column should decide."
                if strategy_filter is None else None
            ),
        }

    supporters = [
        name for name, info in registry.items()
        if caller_supports(info, assay=canon_assay, task="footprinting")
    ]
    def publish(payload: dict[str, Any]) -> dict[str, Any]:
        _attach_resource_rank_provenance(payload, objective)
        return payload

    if not supporters:
        return publish(finish([], [], [], [], (
            f"No caller in the registry supports assay '{canon_assay}'."
        ), None, [], []))
    if objective_status in {"unsupported", "invalid"}:
        return publish(finish([], [], [], [], preference_note, None, [], []))
    if preference_required:
        return publish(finish([], [], [], [], (
            preference_note or "No objective was given."
            + " Integrated Score is not assumed. Ask for accuracy, robustness, speed, memory, "
            "or balanced, or name a primary objective, a secondary objective, and an acceptable loss."
        ), None, [], []))

    excluded: list[dict[str, Any]] = []
    unmeasured: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    eligible: list[dict[str, Any]] = []
    seen: set[str] = set()

    def evidence_for(name: str) -> dict[str, Any]:
        evidence = _evidence_for(
            catalog if use_catalog else None, name, canon_assay, canon_depth, depth_match,
            cell_line=resource_cell, access_reads=n_reads,
            scale_source=data_profile.get("scale_source"))
        _scale_motif_evidence(
            evidence, name, resolved_cell.get("cell_line"), n_tfs)
        return evidence

    def add_excluded(name: str, info: dict[str, Any] | None, reason: str,
                     evidence: dict[str, Any] | None = None) -> None:
        if name in seen:
            return
        seen.add(name)
        evidence = evidence if evidence is not None else evidence_for(name)
        state = "resource_unknown" if "unknown" in reason else "operationally_unavailable"
        excluded.append({
            "caller": name,
            "reason": reason,
            "evidence_state": state,
            "integrated_score": evidence.get("integrated_score"),
            "integrated_score_rank": ranks.get(name),
            "maturity": None if info is None else info.get("maturity"),
            "evidence": evidence,
        })

    for name, info in registry.items():
        if not caller_supports(info, assay=canon_assay, task="footprinting"):
            continue
        if info.get("origin") == "user" and not include_custom:
            add_excluded(name, info, "user method is not auto-recommended")
            continue
        if info.get("maturity") == "blocked" and not include_blocked:
            add_excluded(name, info, "maturity is blocked")
            continue
        if use_catalog:
            evidence = evidence_for(name)
            if _state(evidence) == "benchmark_result_unavailable":
                seen.add(name)
                continue
        if not strategy_matches(info, strategy_filter):
            add_excluded(name, info, f"strategy filter {strategy_filter}")
            continue
        if compute_filter and str(info.get("compute", "cpu")).lower() != compute_filter:
            need = "GPU" if str(info.get("compute", "")).lower() == "gpu" else str(info.get("compute"))
            add_excluded(name, info, f"requires {need}; compute filter is {compute_filter}")
            continue
        evidence = evidence_for(name)
        resource_reasons = _resource_reasons(evidence, max_wall_hours, max_mem_gb)
        if resource_reasons:
            add_excluded(name, info, "; ".join(resource_reasons), evidence)
            continue
        seen.add(name)
        needed = columns
        missing_objective = [column for column in needed if not _column_ready(evidence, column)]
        record = _record(name, info, evidence, ranks.get(name), canon_assay, canon_depth, columns, catalog if use_catalog else None)
        if missing_objective:
            if not evidence.get("has_scientific") and not any(
                    _has_column(evidence, column) for column in ("wall_hours", "peak_mem_gb")):
                unmeasured.append({
                    "caller": name,
                    "reason": "no frozen benchmark row for this assay",
                    "evidence_state": "benchmark_result_unavailable",
                    "maturity": info.get("maturity"),
                })
            else:
                record["evidence_state"] = "benchmark_measured_partial"
                record["missing_columns"] = missing_objective
                partial.append(record)
            continue
        record["evidence_state"] = _state(evidence)
        eligible.append(record)

    if use_catalog:
        for row in catalog.composite:
            if normalize_assay(str(row.get("assay") or "")) != canon_assay:
                continue
            caller = str(row.get("caller") or "")
            if not caller or caller in seen or caller in registry and caller_supports(
                    registry[caller], assay=canon_assay, task="footprinting"):
                continue
            info = registry.get(caller)
            if info is None:
                add_excluded(caller, None, "not in the caller registry", None)
            else:
                add_excluded(caller, info, f"registry does not support assay {canon_assay}")

    if preference_mode:
        gpu_dependent: list[dict[str, Any]] = []

        def cohort_member(name: str) -> dict[str, Any]:
            info = registry.get(name) or {}
            evidence = evidence_for(name)
            record = _record(
                name, info, evidence, ranks.get(name),
                canon_assay, canon_depth, columns,
                catalog if use_catalog else None,
            )
            record["evidence_state"] = _state(evidence)
            record["gpu_class"] = (
                "gpu-required" if str(info.get("compute") or "").lower() == "gpu"
                else "cpu-compatible"
            )
            return record

        def cohort_names(bucket: str) -> list[str]:
            """Frozen cohort for this assay. User methods join only when requested."""
            names: list[str] = []
            if use_catalog:
                for row in catalog.composite:
                    if normalize_assay(str(row.get("assay") or "")) != canon_assay:
                        continue
                    if str(row.get("cohort") or "") != bucket:
                        continue
                    caller_name = str(row.get("caller") or "")
                    if caller_name and caller_name not in names:
                        names.append(caller_name)
            if include_custom:
                for name, info in registry.items():
                    if info.get("origin") != "user" or name in names:
                        continue
                    if not caller_supports(info, assay=canon_assay, task="footprinting"):
                        continue
                    if strategy_bucket(info) != bucket:
                        continue
                    names.append(name)
            return names

        weights = preference_plan["weights"]
        groups: dict[str, Any] = {}
        for bucket in preference_buckets(strategy):
            members = [cohort_member(name) for name in cohort_names(bucket)]
            groups[bucket] = rank_group(
                members, weights, limit=None,
                metric_filters=preference_plan.get("metric_filters"),
            )
        weight_text = ", ".join(f"{key}={value}" for key, value in weights.items())
        lines = [
            f"Preference score uses weights {weight_text}.",
            "Frozen Integrated Score is reported and is not a term in the score.",
            f"Preset is {preference_plan['preset']}.",
        ]
        if preference_plan.get("note"):
            lines.append(str(preference_plan["note"]))
        if len(groups) > 1:
            lines.append(
                "Motif-agnostic and motif-informed lists are separate. "
                "Their leaders are not ranks in one list."
            )
        from .method_identity import display_name as method_display_name

        for name, group in groups.items():
            if group["suggested_caller"]:
                leader = group["recommendations"][0]
                lines.append(
                    f"{name}: suggested {method_display_name(group['suggested_caller'])} "
                    f"with preference score {leader['preference_score']}."
                )
                estimate = (leader.get("evidence") or {}).get("resource_estimate") or {}
                if estimate.get("wall"):
                    lines.append(describe_resource(estimate["wall"], "Core time", "h"))
                if estimate.get("memory"):
                    lines.append(describe_resource(estimate["memory"], "peak memory", "GiB"))
                lines.append(
                    "The score is recalculated for this library. "
                    "Accuracy and robustness use the mean normalized Borda point of the recorded cells. "
                    "Time and memory use the estimated Core time and peak memory. "
                    "The weights are the requested goal. "
                    "Frozen Integrated Score stays on the row and is not a term."
                )
            elif group["tied_callers"]:
                tied_shown = ", ".join(method_display_name(item) for item in group["tied_callers"])
                lines.append(
                    f"{name}: tied preference score among {tied_shown}."
                )
            elif not group["recommendations"]:
                lines.append(f"{name}: the frozen cohort has no callers.")
            lines.append(
                f"{name}: preference scores use all {group['n_complete']} callers "
                "in this list. A missing value shares the worst Borda rank, and that "
                "caller stays in the list."
            )
        lines.append(
            "Motif-agnostic keeps its 8 callers and motif-informed keeps its 7. "
            "Another method is added only when the user asks to compare and recommend it."
        )
        note = " ".join(lines)
        suggestions = [
            group["suggested_caller"] for group in groups.values() if group["suggested_caller"]
        ]
        suggested = suggestions[0] if len(groups) == 1 and len(suggestions) == 1 else None
        shown: list[dict[str, Any]] = []
        for group in groups.values():
            shown.extend(group["recommendations"])
        result = finish(shown, excluded, unmeasured, partial, note, suggested, [], [])
        result["recommendations"] = [] if len(groups) > 1 else shown
        result["suggested_caller"] = suggested
        result["ordering"] = "preference"
        result["explanation"] = note
        result["preference"] = {
            "preset": preference_plan["preset"],
            "weights": weights,
            "scientific_objective": preference_plan["scientific_objective"],
            "computational_priority": preference_plan["computational_priority"],
            "formula": _preference_formula(groups),
            "frozen_integrated_score_in_score": False,
            "limit": PREFERENCE_LIMIT,
        }
        filters = preference_plan.get("metric_filters") or {}
        if filters:
            result["preference"]["metric_filters"] = {
                name: list(metrics) for name, metrics in filters.items()
            }
        result["preference_groups"] = groups
        result["gpu_dependent"] = gpu_dependent
        result["strategy_groups"] = {
            name: group["recommendations"] for name, group in groups.items()
        }
        _attach_resource_rank_provenance(result, objective)
        return _stamp_comparison(result, {
            name: group["recommendations"] for name, group in groups.items()
        })

    def rank_members(members: list[dict[str, Any]]) -> dict[str, Any]:
        """Score one method category. Percentiles and dominance stay inside ``members``."""
        tradeoffs: list[str] = []
        tied: list[str] = []
        ordered: list[dict[str, Any]] = []
        suggested: str | None = None
        note = ""
        balanced_weights: dict[str, float] | None = None
        ranked_objective = objective
        if tolerance_mode:
            primary_col, secondary_col = columns
            present = [
                row for row in members
                if _column_ready(row["evidence"], primary_col)
                and _column_ready(row["evidence"], secondary_col)
            ]
            if not present:
                ordered = []
                suggested, tied = None, []
                note = (
                    f"No caller has both {_LABEL[primary_col]} and {_LABEL[secondary_col]}. "
                    "The acceptable loss was not applied."
                )
            else:
                higher = primary_col in _HIGHER
                best = max(
                    (_number(row["evidence"].get(primary_col)) or 0) if higher
                    else -(_number(row["evidence"].get(primary_col)) or 0)
                    for row in present
                )
                if not higher:
                    best = -best
                kept = []
                dropped = []
                for row in present:
                    value = _number(row["evidence"].get(primary_col)) or 0
                    if higher and value >= best - float(acceptable_loss):
                        kept.append(row)
                    elif not higher and value <= best + float(acceptable_loss):
                        kept.append(row)
                    else:
                        dropped.append(row["caller"])
                ordered = _sort_rows(kept, secondary_col)
                suggested, tied = _leader(ordered, secondary_col)
                note = (
                    f"Primary {_LABEL[primary_col]} best is {best}. "
                    f"Callers within {acceptable_loss} were kept"
                    + (f"; outside that band: {', '.join(dropped)}." if dropped else ".")
                    + f" Those callers are ordered by {_LABEL[secondary_col]}. No weight was used."
                )
                tradeoffs = _tradeoff(ordered, columns)
        elif pareto:
            front = _pareto(members, columns)
            suggested, tied = (front[0]["caller"], [front[0]["caller"]]) if len(front) == 1 else (None, [row["caller"] for row in front])
            if len(front) != 1:
                tied = [row["caller"] for row in front]
                suggested = None
            tradeoffs = _tradeoff(front, columns)
            ordered = front
            record_axes = _record_decision_maps(members)
            if record_axes and all(column in record_axes for column in columns):
                note = (
                    "Pareto comparison on " + ", ".join(_LABEL[column] for column in columns)
                    + ". Each axis is the mean normalized Borda point of that criterion's recorded cells "
                    "in this method category. The frozen column numbers are shown and are not the comparison. "
                    "No weighted score was calculated."
                )
            else:
                note = (
                    "Pareto comparison on " + ", ".join(_LABEL[column] for column in columns)
                    + ". No weighted score was calculated. Integrated Score rank is the frozen table rank."
                )
        elif lexicographic:
            ordered = _sort_priority(members, columns)
            suggested, tied = _priority_leader(ordered, columns)
            record_axes = _record_decision_maps(members)
            if record_axes and any(column in record_axes for column in columns):
                note = (
                    "Ordered by explicit priority "
                    + " then ".join(_LABEL[column] for column in columns)
                    + ". Each priority with recorded cells uses their mean normalized Borda point in this method category. "
                    "Later priorities break ties only. The frozen column numbers are shown and are not the comparison. "
                    "No weighted score was calculated."
                )
            else:
                note = (
                    "Ordered by explicit priority "
                    + " then ".join(_LABEL[column] for column in columns)
                    + ". Later columns break ties only. No weighted score was calculated."
                )
            if suggested is None and tied:
                tradeoffs = _tradeoff(
                    [row for row in ordered if row["caller"] in tied], columns)
        else:
            if columns[0] == "integrated_score":
                balanced_weights = preset_weights("comprehensive", "balanced")
                scored = rank_group(members, balanced_weights, limit=None)
                ordered = list(scored["recommendations"])
                for row in scored["incomplete_evidence"]:
                    row["evidence_state"] = "benchmark_measured_partial"
                    row["missing_columns"] = row.get("preference_missing") or []
                    partial.append(row)
                suggested = scored["suggested_caller"]
                tied = scored["tied_callers"] if suggested is None else []
                ranked_objective = "preference"
                weight_text = ", ".join(f"{key}={value}" for key, value in balanced_weights.items())
                record_backed = _rows_use_records(ordered, balanced_weights)
                if record_backed:
                    basis = (
                        "Each weight is the mean normalized Borda point of those recorded cells. "
                        "The frozen Accuracy, Robustness, and Integrated Score numbers are not terms. "
                    )
                else:
                    basis = (
                        "Recorded cells are not available for every weighted component, "
                        "so this score uses the published column values. "
                        "Those values are not mixed with recorded Borda points. "
                    )
                note = (
                    f"Balanced score is {weight_text}. "
                    "In the general balanced score, accuracy is the largest weight and robustness the smallest. "
                    + basis
                    + f"Scores use all {scored['n_complete']} callers in this list. "
                    "A missing value shares the worst Borda rank, and that caller stays in the list."
                )
            else:
                ordered = _sort_rows(members, columns[0])
                suggested, tied = _leader(ordered, columns[0])
                label = _LABEL[columns[0]]
                if ordered and ordered[0].get("record_score") is not None:
                    note = (
                        f"Ordered by the mean normalized Borda point of recorded {label} cells in this method category. "
                        f"The frozen {label} number is shown and is not the sort key."
                    )
                elif columns[0] == "wall_hours":
                    note = f"Fastest eligible caller by recorded runtime. {label} is not mixed with another column."
                elif columns[0] == "peak_mem_gb":
                    note = f"Lowest recorded peak memory. {label} is not mixed with another column."
                else:
                    note = f"Ordered by frozen {_LABEL[columns[0]]}. Integrated Score rank is unchanged."
        return {
            "ordered": ordered,
            "suggested": suggested,
            "tied": tied,
            "note": note,
            "tradeoffs": tradeoffs,
            "balanced_weights": balanced_weights,
            "objective": ranked_objective,
        }

    def shown_rows(group: dict[str, Any]) -> list[dict[str, Any]]:
        rows = group["ordered"]
        shown = rows[:top_k]
        if group["suggested"] is None and group["tied"] and len(group["tied"]) > top_k:
            shown = [row for row in rows if row["caller"] in set(group["tied"])]
        return shown

    group_payload = {
        bucket: rank_members([row for row in eligible if strategy_bucket(row) == bucket])
        for bucket in preference_buckets(strategy)
    }
    populated = [bucket for bucket, group in group_payload.items() if group["ordered"]]
    balanced_weights = None
    if len(populated) == 1:
        chosen = group_payload[populated[0]]
        ordered = chosen["ordered"]
        suggested = chosen["suggested"]
        tied = chosen["tied"]
        tradeoffs = chosen["tradeoffs"]
        note = chosen["note"]
        balanced_weights = chosen["balanced_weights"]
        objective = chosen["objective"]
    elif len(populated) > 1:
        ordered = []
        suggested = None
        tied = []
        tradeoffs = []
        pieces = [
            "Motif-agnostic and motif-informed lists are scored separately.",
            "Their leaders are not ranks in one list.",
        ]
        for bucket, group in group_payload.items():
            if group["suggested"]:
                pieces.append(f"{bucket}: suggested {group['suggested']}. {group['note']}")
            elif group["tied"] and pareto:
                pieces.append(
                    f"{bucket}: Non-dominated Pareto set: {', '.join(group['tied'])}. "
                    + group["note"]
                )
            elif group["ordered"]:
                pieces.append(f"{bucket}: {group['note']}")
            else:
                pieces.append(f"{bucket}: no caller in this family.")
        note = " ".join(pieces)
    else:
        ordered = []
        suggested = None
        tied = []
        tradeoffs = []
        note = "No benchmark-backed caller satisfies the constraints."

    if max_wall_hours is not None or max_mem_gb is not None:
        note += " Hard resource limits were applied before that order."
    if speed and str(speed).lower() == "fast" and objective == "integrated_score":
        note += " speed=fast does not change the Integrated Score order."
    if unknown_goals:
        note += " Unrecognized objective " + ", ".join(unknown_goals) + " was not scored."
    if use_catalog:
        note += (
            " Figure-2 Integrated Score, Accuracy, and Robustness are not depth-specific and were not adjusted."
        )
        note += _resource_sentence(depth_match, data_profile)
        scoped = ordered + partial + excluded
        if len(populated) > 1:
            scoped = [
                row for group in group_payload.values() for row in group["ordered"]
            ] + partial + excluded
        scope_lines = _sample_scope_lines(scoped)
        if scope_lines:
            note += " " + " ".join(scope_lines)
    if not use_catalog:
        note = ("No frozen benchmark catalog is loaded. "
                "Callers are not ranked and no substitute score was calculated.")
        suggested = None
        tied = []
        ordered = []
    elif not ordered and len(populated) <= 1:
        suggested = None
        tied = []
        if partial:
            note = ("No caller has a complete value for the requested column. "
                    "Partial evidence is listed separately and is not ranked. ") + note
        else:
            note = "No benchmark-backed caller satisfies the constraints. " + note
    reported_ties = tied if suggested is None else []
    result = finish(ordered, excluded, unmeasured, partial, note, suggested, reported_ties, tradeoffs)
    result["comparison_groups"] = {
        bucket: {
            "suggested_caller": group["suggested"],
            "tied_callers": [] if group["suggested"] else group["tied"],
            "recommendations": shown_rows(group),
            "tradeoffs": group["tradeoffs"],
            "n_ranked": len(group["ordered"]),
        }
        for bucket, group in group_payload.items()
    }
    if len(populated) > 1:
        result["recommendations"] = []
        result["suggested_caller"] = None
        result["tied_callers"] = []
        result["tradeoffs"] = []
        result["note"] = note
        result["explanation"] = note
        result["strategy_groups"] = {
            bucket: shown_rows(group)
            for bucket, group in group_payload.items()
            if group["ordered"]
        }
    if balanced_weights is not None:
        result["ordering"] = "preference"
        result["explanation"] = note
        result["preference"] = {
            "preset": "comprehensive_balanced",
            "weights": balanced_weights,
            "scientific_objective": "comprehensive",
            "computational_priority": "balanced",
            "formula": _preference_formula({"balanced": {"recommendations": ordered}}),
            "frozen_integrated_score_in_score": False,
        }
        leader = next((row for row in result["recommendations"] if row["caller"] == suggested), None)
        if leader is not None:
            estimate = (leader.get("evidence") or {}).get("resource_estimate") or {}
            extra = []
            if estimate.get("wall"):
                extra.append(describe_resource(estimate["wall"], "Core time", "h"))
            if estimate.get("memory"):
                extra.append(describe_resource(estimate["memory"], "peak memory", "GiB"))
            if extra:
                result["explanation"] = note + " " + " ".join(extra)
    grouped = result.get("strategy_groups") if isinstance(result.get("strategy_groups"), dict) else None
    _attach_resource_rank_provenance(result, objective)
    if grouped:
        return _stamp_comparison(result, {
            name: rows for name, rows in grouped.items() if isinstance(rows, list)
        })
    return _stamp_comparison(result)


def _aligned_experience(name: str, assay: str, depth: str | None,
                        catalog: BenchmarkCatalog | None,
                        evidence: dict[str, Any]) -> dict[str, Any]:
    """Make experience.metrics the same resource values the rank and explanation use."""
    base = recorded(name, assay, depth, catalog)
    estimate = evidence.get("resource_estimate") or {}
    scope = str(estimate.get("sample_scope") or "")
    if not scope:
        return base
    selected = dict(base.get("metrics") or {})
    selected["wall_hours"] = evidence.get("wall_hours")
    selected["peak_mem_gb"] = evidence.get("peak_mem_gb")
    selected["resource_source"] = evidence.get("resource_source")
    selected["resource_depth"] = evidence.get("resource_depth")
    selected["sample_scope"] = scope
    selected["samples"] = list(estimate.get("samples") or [])
    global_ref = evidence.get("global_resource_reference") or {}
    return {
        **base,
        "metrics": selected,
        "global_reference": {
            "scope": "all_recorded_samples",
            "wall_hours": global_ref.get("wall_hours"),
            "peak_mem_gb": global_ref.get("peak_mem_gb"),
            "samples": global_ref.get("samples"),
            "source": global_ref.get("source"),
            "note": global_ref.get("note"),
        },
        "provenance": {
            "catalog": getattr(catalog, "path", None),
            "caller": name,
            "assay": assay,
            "sample_scope": scope,
            "samples": list(estimate.get("samples") or []),
            "depth": evidence.get("resource_depth"),
            "wall_hours": evidence.get("wall_hours"),
            "peak_mem_gb": evidence.get("peak_mem_gb"),
            "wall_evidence": (estimate.get("wall") or {}).get("evidence"),
            "memory_evidence": (estimate.get("memory") or {}).get("evidence"),
        },
        "note": (
            f"Selected runtime and memory use sample_scope {scope}. "
            "global_reference is the assay-wide median and is not the ranking value. "
            "Pipeline result files are not opened."
        ),
    }


def _record(name: str, info: dict[str, Any], evidence: dict[str, Any], rank: int | None,
            assay: str, depth: str | None, columns: list[str],
            catalog: BenchmarkCatalog | None) -> dict[str, Any]:
    from .method_identity import display_name as method_display_name

    task = _current_task_resource(evidence)
    reasons = _reasons(info, assay, evidence, rank, columns)
    if task.get("explanation"):
        reasons.append(task["explanation"])
    return {
        "caller": name,
        "display_name": method_display_name(name),
        "integrated_score": evidence.get("integrated_score"),
        "integrated_score_rank": rank,
        "current_task_estimate": task,
        "evidence": evidence,
        "evidence_state": _state(evidence),
        "origin": info.get("origin", "shipped"),
        "compute": info.get("compute", "cpu"),
        "strategy": info.get("strategy"),
        "maturity": info.get("maturity"),
        "reasons": reasons,
        "caveats": info.get("caveats", []),
        "command_status": info.get("command_status"),
        "parameters": _parameters(name),
        "experience": _aligned_experience(name, assay, depth, catalog, evidence),
    }


def _fastest(rows: list[dict[str, Any]]) -> str | None:
    known = [row for row in rows if _number(row.get("evidence", {}).get("wall_hours")) is not None]
    if not known:
        return None
    best = min(_number(row["evidence"]["wall_hours"]) for row in known)
    names = [row["caller"] for row in known
             if abs(_number(row["evidence"]["wall_hours"]) - best) <= 1e-9]
    return names[0] if len(names) == 1 else None


def _lowest_memory(rows: list[dict[str, Any]]) -> str | None:
    known = [row for row in rows if _number(row.get("evidence", {}).get("peak_mem_gb")) is not None]
    if not known:
        return None
    best = min(_number(row["evidence"]["peak_mem_gb"]) for row in known)
    names = [row["caller"] for row in known
             if abs(_number(row["evidence"]["peak_mem_gb"]) - best) <= 1e-9]
    return names[0] if len(names) == 1 else None


def _explanation(suggested: str | None, tied: list[str], objective: str | None, columns: list[str],
                 rows: list[dict[str, Any]], excluded: list[dict[str, Any]], assay: str,
                 ranks: dict[str, int], *, preference_required: bool = False,
                 objective_status: str = "supported",
                 depth_match: dict[str, Any] | None = None,
                 preference_note: str = "",
                 partial: list[dict[str, Any]] | None = None,
                 n_ranked: int = 0,
                 n_unmeasured: int = 0) -> str:
    if objective_status == "unsupported":
        return preference_note or (
            "Unsupported objective. Integrated Score was not used and no score was calculated."
        )
    if objective_status == "invalid":
        return preference_note or "The objective value is not usable. No caller was ranked."
    if preference_required or objective_status == "missing":
        if preference_note and preference_note not in {"", "No objective was given."}:
            return preference_note
        return (
            "No recommendation was made. The user did not choose an objective, and "
            "Integrated Score was not assumed. Ask for accuracy, robustness, speed, memory, "
            "or a comprehensive balanced recommendation. Name more than one objective "
            "for a Pareto set, or pass priorities in order when one objective should decide."
        )
    if suggested:
        row = next((item for item in rows if item["caller"] == suggested), None)
        if row is None:
            return f"Suggested caller is {suggested}."
        evidence = row["evidence"]
        parts = [
            f"Suggested caller is {suggested}.",
            f"Assay {assay}.",
            f"Decision column is {_LABEL.get(objective, objective)}.",
            f"Integrated Score {evidence.get('integrated_score')}, frozen-table rank {row.get('integrated_score_rank')}.",
        ]
        if row.get("record_score") is not None:
            parts.append(
                f"Sort key is the mean normalized Borda point of recorded {_LABEL.get(objective, objective)} cells "
                f"({row['record_score']}). The frozen number above is not the sort key."
            )
        for column in columns:
            if column == "integrated_score":
                continue
            parts.append(f"{_LABEL[column]} {evidence.get(column)}.")
        extras = [name for name in ("accuracy", "robustness", "scalability") if name not in columns]
        if extras:
            parts.append(", ".join(f"{_LABEL[name]} {evidence.get(name)}" for name in extras) + ".")
        if evidence.get("overview_conflict"):
            parts.append(evidence["overview_conflict"] + ".")
        estimate = evidence.get("resource_estimate") or {}
        wall = estimate.get("wall") or {}
        memory = estimate.get("memory") or {}
        if wall or memory:
            if wall:
                parts.append(describe_resource(wall, "Core time", "h"))
            if memory:
                parts.append(describe_resource(memory, "peak memory", "GiB"))
            parts.append(
                "Frozen Accuracy, Robustness, and Integrated Score are benchmark composite values. "
                "Integrated Score is not a term in a weighted score."
            )
        if estimate.get("sample_note"):
            parts.append(str(estimate["sample_note"]))
        scope_text = " ".join(_sample_scope_lines(rows + excluded + (partial or [])))
        if scope_text:
            parts.append(scope_text)
        parts.append(f"Registry maturity {row.get('maturity')} is reported separately from this order.")
        if n_ranked == 1:
            parts.append(
                "Only one eligible caller has matching benchmark evidence for this assay; "
                "objective-specific ranking cannot be meaningfully compared."
            )
            parts.append(
                f"Registry or policy exclusions: {len(excluded)}. "
                f"Callers with no frozen benchmark row: {n_unmeasured}."
            )
        elif excluded:
            parts.append(f"{len(excluded)} caller(s) excluded.")
        return " ".join(parts)
    if tied:
        if objective == "pareto":
            recorded = any((item.get("evidence") or {}).get("records") for item in rows)
            basis = (
                "Each axis is the mean normalized Borda point of that objective's recorded cells. "
                if recorded else ""
            )
            return (
                "No single caller was selected. Non-dominated Pareto set: "
                + ", ".join(tied)
                + ". These candidates are non-dominated under the requested objectives. "
                + basis
                + "No weighted score was applied. Ask which benchmark column should decide."
            )
        return (
            f"No single caller was selected. Tied on {_LABEL.get(objective, objective)}: "
            + ", ".join(tied)
            + ". Ask which benchmark column should decide. No weighted score was used."
        )
    if not rows:
        scope_text = " ".join(_sample_scope_lines(excluded + (partial or [])))
        base = (
            "No benchmark-backed recommendation. No caller has both registry support "
            "and a usable value for the requested column. "
            "Excluded callers and callers with no frozen row are listed separately. "
            "No substitute score was used."
        )
        sample = next((row for row in (partial or []) + excluded if row.get("evidence")), None)
        detail = ""
        if sample is not None:
            estimate = (sample.get("evidence") or {}).get("resource_estimate") or {}
            bits = []
            if estimate.get("wall"):
                bits.append(describe_resource(estimate["wall"], "Core time", "h"))
            if estimate.get("memory"):
                bits.append(describe_resource(estimate["memory"], "peak memory", "GiB"))
            detail = " ".join(bits)
        text = " ".join(part for part in (base, detail, scope_text) if part)
        return text
    return "No unique recommendation. " + " ".join(
        f"{row['caller']} Integrated Score {row.get('integrated_score')} rank {ranks.get(row['caller'])}."
        for row in rows[:5]
    )

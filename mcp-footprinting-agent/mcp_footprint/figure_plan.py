"""Decide which figures a run should draw, from purpose, stage, and artifacts.

``plan_figures`` and ``refresh_delivery`` do not draw and do not list manuscript
panels. ``settle_figures`` calls the existing tools after a phase:
``summarize_run``, ``plot_data``, ``plot_benchmark``, ``plot_length_ridges``,
and ``plot_interval_jaccard``. Paper-figure scripts are not called from the
workflow.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any


# category, status, tool, earliest stage, purposes, required artifact keys
_CAPABILITIES: tuple[dict[str, Any], ...] = (
    {
        "category": "schematic",
        "status": "incomplete",
        "tool": "plot_method_overview",
        "stage": "report",
        "purposes": ("user_request",),
        "requires": (),
        "role": "requested",
        "note": "The paper method overview is a fixed script. A workflow schematic is not generated from a table.",
    },
    {
        "category": "footprint_count",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "caller",
        "purposes": ("footprint", "comparison", "qc"),
        "requires": ("footprint_bed",),
        "role": "default",
        "note": "Counts, both ends of a cell-type ranking, and length summaries are written by summarize_run. plot_data draws one bar chart from a count table.",
    },
    {
        "category": "caller_jaccard",
        "status": "incomplete",
        "tool": "plot_data",
        "stage": "comparison",
        "purposes": ("comparison", "benchmark"),
        "requires": ("caller_jaccard_matrix",),
        "role": "default",
        "note": "A prepared caller-by-caller matrix is a heatmap with a blank diagonal and a high percentile colour cap. The plotter does not compute the matrix. summarize_run compares caller counts, not caller Jaccard.",
    },
    {
        "category": "group_jaccard",
        "status": "sufficient",
        "tool": "plot_interval_jaccard",
        "stage": "comparison",
        "purposes": ("comparison", "lineage"),
        "requires": ("group_jaccard_matrix",),
        "role": "default",
        "note": "plot_interval_jaccard draws one full-page interval-Jaccard square and needs a class table when names are coloured. summarize_run draws base-pair Jaccard from group BEDs; that is a different quantity.",
    },
    {
        "category": "mds",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "comparison",
        "purposes": ("comparison", "lineage"),
        "requires": ("group_beds",),
        "role": "default",
        "note": "summarize_run embeds base-pair Jaccard. plot_data scatters coordinates that already exist. Class ellipses are not drawn.",
    },
    {
        "category": "group_tf",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "motif",
        "purposes": ("tf", "lineage"),
        "requires": ("motif_annotation", "group_beds"),
        "role": "default",
        "note": "summarize_run computes log2 occupancy versus the other groups and keeps the TFs and groups with the highest maximum, ties broken by name. A long table can be filtered with select_specificity before plot_data.",
    },
    {
        "category": "motif_profile",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "motif",
        "purposes": ("tf",),
        "requires": ("motif_profile",),
        "role": "default",
        "note": "Strand and with-versus-without-footprint curves are drawn when the profile table exists. plot_data draws the same table as a line chart.",
    },
    {
        "category": "motif_bound_rank",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "motif",
        "purposes": ("tf",),
        "requires": ("bindetect_results",),
        "role": "default",
        "note": "Bound-count bars come from the BINDetect table. They do not require footprint_tf_annotations.tsv. summarize_run also checks that file when a footprint BED is already present.",
    },
    {
        "category": "representative_tn5",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "caller",
        "purposes": ("footprint", "tf", "qc"),
        "requires": ("footprint_bed",),
        "role": "default",
        "note": "One highest-scoring interval, 50 bp on each side, with other intervals in the window marked. It is not the mean of many footprints.",
    },
    {
        "category": "position_score",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "caller",
        "purposes": ("footprint", "tf", "qc"),
        "requires": ("footprint_bed",),
        "role": "default",
        "note": "Histogram of the score column on footprints.bed. It does not use footprint_tf_annotations.tsv.",
    },
    {
        "category": "motif_bound_distribution",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "motif",
        "purposes": ("tf",),
        "requires": ("bindetect_results",),
        "role": "default",
        "note": "Histogram of BINDetect bound counts, one motif per observation. It does not use footprint_tf_annotations.tsv. A missing BINDetect table blocks only this figure.",
    },
    {
        "category": "motif_score_distribution",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "motif",
        "purposes": ("tf",),
        "requires": ("bindetect_results",),
        "role": "default",
        "note": "Histogram of the footprint score on rows whose name is one motif. It reads footprints.bed column 5, not a PWM bit score, and it does not use footprint_tf_annotations.tsv.",
    },
    {
        "category": "motif_sequence_logo",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "motif",
        "purposes": ("tf",),
        "requires": ("motif_logo",),
        "role": "optional",
        "note": "An existing TFBS logo PNG. A directory without a PNG is not a logo. It does not use footprint_tf_annotations.tsv.",
    },
    {
        "category": "occupancy_hexbin",
        "status": "sufficient",
        "tool": "plot_data",
        "stage": "motif",
        "purposes": ("tf",),
        "requires": ("occupancy_xy",),
        "role": "optional",
        "note": "kind=hexbin uses two numeric columns. It is not drawn unless those columns, or an explicit request, are present.",
    },
    {
        "category": "lineage_composition",
        "status": "sufficient",
        "tool": "plot_lineage_composition",
        "stage": "motif",
        "purposes": ("lineage", "tf"),
        "requires": ("group_annotations",),
        "role": "optional",
        "note": "Stacked share of footprint–TF assignments. A row with several TFs counts once per TF; rows with no TF are unannotated. summarize_run's no-TF / one-TF / several-TF bars stay a separate figure.",
    },
    {
        "category": "upset",
        "status": "sufficient",
        "tool": "plot_upset",
        "stage": "comparison",
        "purposes": ("comparison",),
        "requires": ("caller_beds",),
        "role": "default",
        "note": "Membership matrix of maximal union spans. A caller is a member when its merged intervals overlap the span by at least one base, the same overlap used for Jaccard.",
    },
    {
        "category": "length_ridge",
        "status": "sufficient",
        "tool": "plot_length_ridges",
        "stage": "caller",
        "purposes": ("footprint", "qc"),
        "requires": ("length_hist",),
        "role": "default",
        "note": "plot_length_ridges draws a grid or a ranked ridge from histogram tables or BED specs. summarize_run draws length violins from BEDs.",
    },
    {
        "category": "chromosome_density",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "caller",
        "purposes": ("footprint", "qc"),
        "requires": ("footprint_bed",),
        "role": "default",
        "note": "Chromosome counts, and counts per megabase when chromosome lengths are available, are part of summarize_run. plot_data draws a prepared count table.",
    },
    {
        "category": "depth_metrics",
        "status": "sufficient",
        "tool": "plot_benchmark",
        "stage": "evaluate",
        "purposes": ("benchmark", "depth"),
        "requires": ("depth_table",),
        "role": "default",
        "note": "plot_benchmark draws evaluate metrics.json. A depth-by-metric table is a plot_data line. Neither tool subsamples reads.",
    },
    {
        "category": "runtime_memory",
        "status": "sufficient",
        "tool": "plot_data",
        "stage": "report",
        "purposes": ("resource",),
        "requires": ("resource_table",),
        "role": "default",
        "note": "Drawn only from a real resource table. The workflow does not invent runtime or memory.",
    },
    {
        "category": "genetic_enrichment",
        "status": "sufficient",
        "tool": "summarize_run",
        "stage": "gchromvar",
        "purposes": ("enrichment",),
        "requires": ("enrichment_table",),
        "role": "default",
        "note": "summarize_run marks BH q < 0.05 on a g-chromVAR table. plot_gwas_enrichment draws the paper LDSC and g-chromVAR scripts when that analysis root is configured.",
    },
)


_GOAL_PURPOSE = {
    "footprint_only": "footprint",
    "footprint_motif": "tf",
    "footprint_evaluate": "benchmark",
    "gwas_ldsc": "enrichment",
    "gwas_gchromvar": "enrichment",
    "gwas_full": "enrichment",
}

_STAGE_ORDER = (
    "setup", "prep_chain", "caller", "motif", "comparison", "evaluate",
    "ldsc", "gchromvar", "downstream", "external_evaluate", "benchmark", "report",
)


def capabilities() -> list[dict[str, Any]]:
    return [dict(row) for row in _CAPABILITIES]


def select_specificity(rows: list[dict[str, Any]], *, n_tf: int = 10, n_group: int = 20,
                       value: str = "log2_fc_vs_other") -> dict[str, Any]:
    """Keep the groups and TFs with the highest maximum, ties broken by name.

    ``rows`` use ``cell_type`` or ``group``, ``tf``, and ``value``. The result
    is a wide table, one column per selected group, ready for ``plot_data``.
    """
    if n_tf < 1 or n_group < 1:
        raise ValueError("n_tf and n_group must be positive")
    parsed: list[tuple[str, str, float]] = []
    for row in rows:
        group = str(row.get("group") or row.get("cell_type") or "").strip()
        tf = str(row.get("tf") or "").strip()
        raw = row.get(value)
        if not group or not tf or raw is None or str(raw).strip() == "":
            continue
        parsed.append((group, tf, float(raw)))
    if not parsed:
        raise ValueError(f"no rows with group, tf, and {value}")
    tf_max: dict[str, float] = {}
    group_max: dict[str, float] = {}
    for group, tf, number in parsed:
        tf_max[tf] = max(tf_max.get(tf, number), number)
        group_max[group] = max(group_max.get(group, number), number)
    tfs = sorted(tf_max, key=lambda name: (-tf_max[name], name))[:n_tf]
    groups = sorted(group_max, key=lambda name: (-group_max[name], name))[:n_group]
    chosen = {(group, tf): number for group, tf, number in parsed
              if group in groups and tf in tfs}
    wide = []
    for tf in tfs:
        wide.append({"tf": tf, **{group: chosen.get((group, tf)) for group in groups}})
    return {"tfs": tfs, "groups": groups, "rows": wide, "value": value}


def _path_present(artifacts: dict[str, Any], key: str) -> bool:
    """True only for a recorded path. A boolean is not a path."""
    value = artifacts.get(key)
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return any(str(item).strip() for item in value)
    return False


def _explanation(category: str) -> dict[str, Any]:
    viz = Path(__file__).resolve().parents[1] / "drivers" / "_lib" / "viz"
    if str(viz) not in sys.path:
        sys.path.insert(0, str(viz))
    import figure_catalog
    return figure_catalog.fields_for_category(category)


def _paper(category: str) -> dict[str, str]:
    from .figure_artifacts import paper_for
    return paper_for(category)


def _present(artifacts: dict[str, Any], key: str) -> bool:
    value = artifacts.get(key)
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value > 0
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _count(artifacts: dict[str, Any], key: str) -> int:
    try:
        return int(artifacts.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _pathish(artifacts: dict[str, Any], key: str) -> bool:
    value = artifacts.get(key)
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return any(str(item).strip() for item in value)
    return False


def _spec_count(artifacts: dict[str, Any], key: str) -> int:
    value = artifacts.get(key)
    if isinstance(value, str):
        return sum(1 for item in value.replace("\n", ",").split(",") if item.strip())
    if isinstance(value, (list, tuple)):
        return sum(1 for item in value if str(item).strip())
    return 1 if _present(artifacts, key) else 0


def _caller_count(artifacts: dict[str, Any]) -> int:
    return max(
        _count(artifacts, "n_callers"),
        _spec_count(artifacts, "caller_beds"),
        _spec_count(artifacts, "method_beds"),
    )


def _ahead(stage: str, earliest: str, planned: set[str]) -> bool:
    """True when this workflow can still produce the input later."""
    order = {name: index for index, name in enumerate(_STAGE_ORDER)}
    if stage in {"", "planned"}:
        return earliest in planned or any(order.get(item, -1) >= order.get(earliest, 99) for item in planned)
    if stage not in order or earliest not in order:
        return False
    return order[stage] < order[earliest]


def _purpose(purpose: str, goal: str, artifacts: dict[str, Any]) -> str:
    named = str(purpose or "").strip().lower()
    if named:
        return named
    from_goal = _GOAL_PURPOSE.get(str(goal or "").strip())
    if from_goal:
        return from_goal
    if _count(artifacts, "n_callers") >= 2 or _count(artifacts, "n_groups") >= 2:
        return "comparison"
    return "footprint"


def _contract_figure_inputs(plan: dict[str, Any]) -> dict[str, Any]:
    """Figures read READY contract artifacts. A directory scan is not a source."""
    found: dict[str, Any] = {"artifacts_scanned": False, "source": "artifact_contract", "figure_host": "contract"}
    names = {
        "caller.footprints": "footprint_bed",
        "motif.scored_bed": "scored_bed",
        "evaluate.summary": "evaluate_summary",
    }
    from .task_plan import _ready_step_output
    for artifact_id, key in names.items():
        location = _ready_step_output(plan, artifact_id, None)
        if location:
            found[key] = location
    if found.get("footprint_bed"):
        found["bed"] = found["footprint_bed"]
    return found


def plan_figures(purpose: str = "", stage: str = "", artifacts: dict[str, Any] | None = None,
                 requested: list[str] | None = None, goal: str = "",
                 stages_planned: list[str] | None = None) -> dict[str, Any]:
    """Return one decision per capability. Does not draw and does not invent inputs."""
    have = dict(artifacts or {})
    current = str(stage or "planned").strip().lower() or "planned"
    planned = {str(item).strip().lower() for item in (stages_planned or []) if str(item).strip()}
    asked = {str(item).strip().lower() for item in (requested or []) if str(item).strip()}
    unknown = sorted(asked - {row["category"] for row in _CAPABILITIES})
    why = _purpose(purpose, goal, have)
    existing = have.get("existing_figures") if isinstance(have.get("existing_figures"), dict) else {}
    figures: list[dict[str, Any]] = []
    for row in _CAPABILITIES:
        category = row["category"]
        explicit = category in asked
        applicable = explicit or why in row["purposes"] or (
            why == "qc" and "footprint" in row["purposes"]
        )
        if category == "upset" and (
            _spec_count(have, "caller_beds") >= 2 or _spec_count(have, "method_beds") >= 2
        ):
            applicable = True
        if category == "lineage_composition" and _pathish(have, "group_annotations"):
            applicable = True
        if why == "comparison" and category in {"caller_jaccard", "group_jaccard", "mds"}:
            applicable = True
        decision = _decide(row, have, current, planned, applicable, explicit, existing.get(category))
        decision["role"] = "requested" if explicit else row["role"]
        if not applicable and decision["decision"] == "skip":
            decision["role"] = "not_applicable"
        figures.append(decision)
    ready = [item["category"] for item in figures if item["decision"] in {"ready", "reuse"}]
    return {
        "ok": True,
        "purpose": why,
        "stage": current,
        "stages_planned": sorted(planned),
        "figures": figures,
        "ready": ready,
        "unknown_requests": unknown,
    }


def _decide(row: dict[str, Any], have: dict[str, Any], stage: str, planned: set[str],
            applicable: bool, explicit: bool, existing: Any) -> dict[str, Any]:
    category = row["category"]
    base = {
        "category": category,
        "status": row["status"],
        "tool": row["tool"],
        "earliest_stage": row["stage"],
        "quality": "exploratory" if row["tool"] == "plot_data" else "operational",
        "note": row["note"],
    }
    if row["role"] == "requested" and not explicit:
        applicable = False
    if not applicable:
        return {**base, "decision": "skip", "reason": "not used for this purpose"}
    if isinstance(existing, str) and existing.strip():
        return {**base, "decision": "reuse", "reason": "a matching figure is already recorded",
                "figure": existing.strip()}
    if category == "schematic":
        return {**base, "decision": "not_implemented",
                "reason": "no schematic is generated from the run; plot_method_overview only redraws the paper method figure"}
    if category == "upset" and _caller_count(have) < 2:
        reason = "needs at least two callers with footprint intervals"
        if _ahead(stage, row["stage"], planned):
            return {**base, "decision": "defer", "reason": reason}
        if explicit:
            return {**base, "decision": "blocked", "reason": reason}
        return {**base, "decision": "skip", "reason": reason}
    missing = _missing(row, have)
    if missing and row["role"] == "optional" and not explicit:
        return {**base, "decision": "skip", "reason": "optional input is absent", "missing": missing}
    if missing:
        if _ahead(stage, row["stage"], planned):
            return {**base, "decision": "defer",
                    "reason": f"wait until {row['stage']}; still missing " + ", ".join(missing),
                    "missing": missing}
        return {**base, "decision": "blocked",
                "reason": "required input is missing: " + ", ".join(missing),
                "missing": missing}
    tool, extra = _tool_for(row, have)
    return {**base, "decision": "ready", "tool": tool, "reason": extra}


def _missing(row: dict[str, Any], have: dict[str, Any]) -> list[str]:
    category = row["category"]
    if category == "caller_jaccard":
        if _present(have, "caller_jaccard_matrix"):
            return []
        return ["caller_jaccard_matrix"]
    if category == "group_jaccard":
        if _path_present(have, "group_jaccard_matrix"):
            return []
        if _count(have, "n_groups") >= 2 and (
            _path_present(have, "group_beds") or _path_present(have, "footprint_bed")
            or _path_present(have, "run_dir")
        ):
            return []
        return ["group_jaccard_matrix or group_beds"]
    if category == "mds":
        if _path_present(have, "mds_coordinates"):
            return []
        if _count(have, "n_groups") >= 2 and (
            _path_present(have, "group_beds") or _path_present(have, "footprint_bed")
            or _path_present(have, "run_dir")
        ):
            return []
        return ["mds_coordinates or group_beds"]
    if category == "group_tf":
        if _path_present(have, "specificity_table"):
            return []
        if _path_present(have, "motif_annotation") and _count(have, "n_groups") >= 2:
            return []
        missing = []
        if not _path_present(have, "motif_annotation"):
            missing.append("motif_annotation")
        if _count(have, "n_groups") < 2:
            missing.append("n_groups>=2")
        return missing
    if category == "motif_bound_rank":
        if _path_present(have, "bindetect_results") or _path_present(have, "footprint_bed"):
            return []
        return ["bindetect_results or footprints.bed"]
    if category in {"motif_bound_distribution", "motif_score_distribution"}:
        if _path_present(have, "bindetect_results"):
            return []
        return ["bindetect_results"]
    if category == "motif_profile":
        if _path_present(have, "motif_profile"):
            return []
        return ["motif_profile"]
    if category == "representative_tn5":
        if have.get("artifacts_scanned") and not _path_present(have, "footprint_bed"):
            return ["footprints.bed"]
        missing = []
        if not (_path_present(have, "run_dir") or _path_present(have, "footprint_bed")):
            missing.append("run_dir or footprint_bed")
        if not _path_present(have, "bam"):
            missing.append("bam")
        return missing
    if category in {"footprint_count", "position_score"}:
        if have.get("artifacts_scanned") and not _path_present(have, "footprint_bed"):
            return ["footprints.bed"]
        if _path_present(have, "run_dir") or _path_present(have, "footprint_bed"):
            return []
        return ["run_dir"]
    if category == "chromosome_density" and (
        _path_present(have, "chromosome_table") or _path_present(have, "footprint_bed")
        or (not have.get("artifacts_scanned") and _path_present(have, "run_dir"))
    ):
        return []
    if category == "chromosome_density":
        return ["footprints.bed" if have.get("artifacts_scanned") else "run_dir"]
    if category == "length_ridge" and (
        _path_present(have, "length_hist") or _path_present(have, "footprint_bed")
        or (not have.get("artifacts_scanned") and _path_present(have, "run_dir"))
    ):
        return []
    if category == "length_ridge":
        return ["length_hist or run_dir"]
    if category == "depth_metrics" and (
        _path_present(have, "evaluate_run_dir") or _path_present(have, "evaluate_metrics")
        or _path_present(have, "depth_table")
    ):
        return []
    if category == "depth_metrics":
        return ["evaluate_run_dir"]
    if category == "genetic_enrichment" and (
        _path_present(have, "enrichment_table") or _path_present(have, "enrichment")
    ):
        return []
    if category == "genetic_enrichment":
        return ["enrichment_table"]
    if category == "upset":
        if _spec_count(have, "caller_beds") >= 2 or _spec_count(have, "method_beds") >= 2:
            return []
        return ["caller_beds"]
    if category == "lineage_composition":
        if _pathish(have, "group_annotations"):
            return []
        if _pathish(have, "motif_annotation") and _count(have, "n_groups") >= 2:
            return []
        return ["group_annotations"]
    return [key for key in row["requires"] if not _present(have, key)]


def _tool_for(row: dict[str, Any], have: dict[str, Any]) -> tuple[str, str]:
    category = row["category"]
    if category == "caller_jaccard":
        return "plot_data", "heatmap, mask_diagonal, vmax_percentile=98"
    if category == "group_jaccard":
        if _present(have, "group_jaccard_matrix") and _present(have, "class_table"):
            return "plot_interval_jaccard", "full-page interval Jaccard; pass every matrix that shares the colour scale in one call"
        if _present(have, "group_jaccard_matrix"):
            return "plot_data", "heatmap of the prepared interval matrix; class colours need a class table"
        return "summarize_run", "computes base-pair Jaccard from group BEDs, then MDS and a heatmap when there are at most 20 groups"
    if category == "mds":
        if _present(have, "mds_coordinates"):
            return "plot_data", "scatter of mds_1 and mds_2; no class ellipse"
        return "summarize_run", "classical MDS of base-pair Jaccard"
    if category == "group_tf" and _path_present(have, "specificity_table") and not _path_present(have, "motif_annotation"):
        return "plot_data", "filter the long table with select_specificity, then heatmap"
    if category == "motif_profile" and _path_present(have, "motif_profile") and not (
        _path_present(have, "run_dir") or _path_present(have, "footprint_bed")
    ):
        return "plot_data", "line plot of offset and signal"
    if category == "length_ridge" and _present(have, "length_hist"):
        return "plot_length_ridges", "histogram table or BED spec"
    if category == "length_ridge":
        return "summarize_run", "length violins from footprint BEDs"
    if category == "chromosome_density" and _present(have, "chromosome_table"):
        return "plot_data", "bar of a prepared chromosome count table"
    if category == "depth_metrics" and _path_present(have, "depth_table") and not (
        _path_present(have, "evaluate_metrics") or _path_present(have, "evaluate_run_dir")
    ):
        return "plot_data", "line plot of metric against depth"
    if category == "depth_metrics":
        return "plot_benchmark", "evaluate metrics.json panels"
    if category == "footprint_count" and _path_present(have, "count_table") and not (
        _path_present(have, "footprint_bed") or _path_present(have, "run_dir")
    ):
        return "plot_data", "bar of a prepared count table; one end of the ranking unless summarize_run draws both"
    if category == "occupancy_hexbin":
        return "plot_data", "kind=hexbin on the two numeric columns"
    if category == "runtime_memory":
        return "plot_data", "bar or line of the resource table"
    if category == "lineage_composition":
        return "plot_lineage_composition", "stacked share of footprint–TF assignments; count mode is written beside it"
    if category == "upset":
        return "plot_upset", "membership matrix of maximal union spans"
    return row["tool"], row["note"]


def plan_for_request(plan: dict[str, Any] | None, user_inputs: dict[str, Any] | None,
                     phases: list[str] | None = None) -> dict[str, Any]:
    """Figure decisions for a confirmed request. Paths already supplied count as present."""
    plan = plan or {}
    user_inputs = user_inputs or {}
    paths = user_inputs.get("paths") if isinstance(user_inputs.get("paths"), dict) else {}
    artifacts: dict[str, Any] = {
        "bam": bool(paths.get("bam") or paths.get("cram")),
        "peaks": bool(paths.get("peaks")),
        "fragments": bool(paths.get("fragments")),
        "footprint_bed": bool(paths.get("footprint_bed")),
        "gwas": bool(paths.get("sumstats") or paths.get("phenotype_table")),
    }
    stages = [str(item) for item in (plan.get("stages") or [])]
    if "caller" in stages:
        artifacts["n_groups"] = 1
    return plan_figures(
        goal=str(plan.get("goal") or ""),
        stage="planned",
        stages_planned=[str(item) for item in (phases or [])] + stages,
        artifacts=artifacts,
    )


def bind_delivery(plan: dict[str, Any], results: dict[str, Any] | None = None) -> dict[str, Any]:
    """Separate a plan decision from execution and delivery.

    A ``ready`` decision is ``pending`` until a tool result is recorded.
    ``results`` maps a category to ``{ok, figure, error}``. A failed figure
    does not change ``analysis_ok``.
    """
    done = results or {}
    rows: list[dict[str, Any]] = []
    for item in plan.get("figures") or []:
        category = item["category"]
        decision = item["decision"]
        result = done.get(category) if isinstance(done.get(category), dict) else None
        execution = "not_run"
        delivery = "not_delivered"
        figure = item.get("figure") or ""
        error = ""
        if decision == "reuse":
            execution, delivery = "reused", "delivered"
        elif decision == "defer":
            execution, delivery = "not_run", "held"
        elif decision == "ready":
            if result is None:
                execution, delivery = "pending", "not_delivered"
            elif result.get("ok"):
                execution, delivery = "generated", "delivered"
                figure = str(result.get("figure") or "")
            else:
                execution, delivery = "failed", "failed"
                error = str(result.get("error") or "figure tool failed")
        rows.append({
            "category": category,
            "decision": decision,
            "tool": item.get("tool") or "",
            "execution": execution,
            "delivery": delivery,
            "figure": figure,
            "error": error,
            "reason": item.get("reason") or "",
            **_explanation(category),
            **_paper(category),
        })
    return {
        "ok": True,
        "draws": False,
        "analysis_ok": True,
        "purpose": plan.get("purpose"),
        "stage": plan.get("stage"),
        "figures": rows,
        "pending": [row["category"] for row in rows if row["execution"] == "pending"],
        "generated": [row["category"] for row in rows if row["execution"] == "generated"],
        "reused": [row["category"] for row in rows if row["execution"] == "reused"],
        "failed": [row["category"] for row in rows if row["execution"] == "failed"],
        "held": [row["category"] for row in rows if row["delivery"] == "held"],
    }


def refresh_delivery(manifest: dict[str, Any], phase: str, phase_ok: bool,
                     results: dict[str, Any] | None = None,
                     recorded: dict[str, Any] | None = None,
                     executor: Any = None,
                     cfg: Any = None,
                     registry: Any = None) -> dict[str, Any]:
    """Re-plan after a workflow phase. Does not draw and does not open result files.

    Recorded values are paths. A boolean does not stand in for a path, and a
    path that the phase result did not contain is not invented. A category
    whose path is still missing is ``blocked`` once its stage has passed, or
    ``defer`` while that stage is still ahead.
    """
    plan = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else {}
    user_inputs = manifest.get("user_inputs") if isinstance(manifest.get("user_inputs"), dict) else {}
    paths = user_inputs.get("paths") if isinstance(user_inputs.get("paths"), dict) else {}
    artifacts: dict[str, Any] = {}
    bam = paths.get("bam") or paths.get("cram")
    if isinstance(bam, str) and bam.strip():
        artifacts["bam"] = bam.strip()
    for key, value in paths.items():
        if isinstance(value, str) and value.strip():
            artifacts[str(key)] = value.strip()
    basis = "supplied_path"
    if phase_ok:
        for key, value in (recorded or {}).items():
            if isinstance(value, str) and value.strip():
                artifacts[str(key)] = value.strip()
                basis = "recorded_path"
            elif isinstance(value, (list, tuple)) and any(str(item).strip() for item in value):
                artifacts[str(key)] = [str(item).strip() for item in value if str(item).strip()]
                basis = "recorded_path"
            elif key == "n_groups" and isinstance(value, int) and value > 0:
                artifacts["n_groups"] = value
                basis = "recorded_path"
            elif key == "artifacts_scanned" and value is True:
                artifacts["artifacts_scanned"] = True
                basis = "recorded_path"
    beds = artifacts.get("group_beds") or artifacts.get("caller_beds")
    if "n_groups" not in artifacts and isinstance(beds, list) and len(beds) >= 2:
        artifacts["n_groups"] = len(beds)
    if "n_groups" not in artifacts and isinstance(beds, str) and beds.count(",") >= 1:
        artifacts["n_groups"] = len([part for part in beds.split(",") if part.strip()])
    run_dir = artifacts.get("run_dir")
    bound_cfg, bound_executor, bind_error = bind_figure_execution_context(
        cfg, manifest, registry=registry, executor=executor,
    )
    if bind_error:
        artifacts["delivery_dir_error"] = bind_error
        if task_recorded_executor_id(manifest):
            artifacts["executor_id"] = task_recorded_executor_id(manifest)
    else:
        cfg = bound_cfg
        executor = _keep_matching_executor(executor, bound_executor)
    executor = _task_executor(executor)
    identity = execution_identity_of(
        manifest, executor, cfg=cfg, registry=registry,
    )
    if identity.get("executor_id") and not artifacts.get("executor_id"):
        artifacts["executor_id"] = identity["executor_id"]
    if identity.get("execution_mode"):
        artifacts["execution_mode"] = identity["execution_mode"]
    if identity.get("runs_root"):
        artifacts["runs_root"] = identity["runs_root"]
    host = figure_host_name(executor)
    if host:
        artifacts["figure_host"] = host
    if not artifacts.get("delivery_dir_error"):
        placed = ensure_figure_delivery_dir(
            manifest,
            cfg=cfg,
            figure_host=str(artifacts.get("figure_host") or ""),
            runs_root=str(identity.get("runs_root") or getattr(cfg, "runs_root", "") or ""),
        )
        if not placed.get("ok"):
            error = str(placed.get("error") or "figure delivery directory is unavailable")
            # A local plan with no task yet still reports which analysis path is
            # missing. It does not invent an archive. Remote delivery stays blocked
            # until a task_id or a session on that executor exists.
            anonymous_local = (
                str(artifacts.get("figure_host") or "") != "remote"
                and not _task_id_of(manifest)
                and not str(manifest.get("session_dir") or "").strip()
                and "registered task_id or session_dir" in error
            )
            if not anonymous_local:
                artifacts["delivery_dir_error"] = error
        else:
            artifacts["delivery_dir"] = placed["delivery_dir"]
            artifacts["figure_return_dir"] = placed["figure_return_dir"]
            if placed.get("session_dir"):
                artifacts["session_dir"] = placed["session_dir"]
            if placed.get("runs_root"):
                artifacts["runs_root"] = placed["runs_root"]
    if (
        isinstance(run_dir, str)
        and run_dir.strip()
        and not artifacts.get("delivery_dir_error")
        and not artifacts.get("figure_host_error")
    ):
        from .figure_artifacts import discover_for_executor

        request_plan = manifest.get("request_plan") if isinstance(manifest.get("request_plan"), dict) else {}
        workflow = request_plan.get("workflow") if isinstance(request_plan.get("workflow"), dict) else {}
        if request_plan.get("frozen") or workflow.get("frozen") is True:
            found = _contract_figure_inputs(request_plan)
        else:
            found = discover_for_executor(run_dir, executor)
        if found.get("figure_host_error"):
            artifacts["figure_host"] = found.get("figure_host") or artifacts.get("figure_host") or host
            artifacts["figure_host_error"] = found["figure_host_error"]
        else:
            for key, value in found.items():
                if key not in artifacts or key in {"artifacts_scanned", "figure_host", "executor_id"}:
                    artifacts[key] = value
    elif "figure_host" not in artifacts:
        artifacts["figure_host"] = host
    stages = {str(item) for item in (plan.get("stages") or [])}
    stages_planned = [str(item) for item in (manifest.get("phases") or [])] + list(stages)
    existing = user_inputs.get("existing_figures")
    if isinstance(existing, dict):
        artifacts["existing_figures"] = existing
    requested = plan.get("requested_figures") or plan.get("requested")
    decision = plan_figures(
        goal=str(plan.get("goal") or ""),
        stage=phase if phase_ok else "planned",
        stages_planned=stages_planned,
        artifacts=artifacts,
        requested=requested if isinstance(requested, list) else None,
    )
    delivery = bind_delivery(decision, results)
    _stamp_sources(delivery, artifacts)
    delivery["artifact_basis"] = basis
    delivery["phase"] = phase
    delivery["phase_ok"] = bool(phase_ok)
    delivery["inputs"] = _string_inputs(manifest)
    for key, value in artifacts.items():
        if isinstance(value, str) and value.strip():
            delivery["inputs"][key] = value.strip()
        elif isinstance(value, list) and value:
            delivery["inputs"][key] = list(value)
        elif key == "n_groups" and isinstance(value, int):
            delivery["inputs"][key] = value
    for key in (
        "delivery_dir", "figure_return_dir", "session_dir", "executor_id",
        "execution_mode", "figure_host", "runs_root",
    ):
        if artifacts.get(key):
            delivery[key] = artifacts[key]
    if identity.get("task_id"):
        delivery["task_id"] = identity["task_id"]
    if identity.get("run_id"):
        delivery["run_id"] = identity["run_id"]
    host_error = str(
        artifacts.get("figure_host_error") or artifacts.get("delivery_dir_error") or ""
    ).strip()
    if host_error:
        for row in delivery.get("figures") or []:
            if not isinstance(row, dict):
                continue
            if row.get("decision") in {"skip", "not_implemented", "defer"}:
                continue
            row["decision"] = "blocked"
            row["execution"] = "not_run"
            row["delivery"] = "not_delivered"
            row["error"] = host_error
            row["reason"] = host_error
            row["figure"] = ""
    delivery["calls"] = []
    return _reindex(delivery)


# Panel keys written by one summarize_run call. A category is generated only
# when one of its keys comes back with a figure path.
_SUMMARIZE_PANELS: dict[str, tuple[str, ...]] = {
    "footprint_count": ("celltype_counts", "footprint_length"),
    "length_ridge": ("celltype_length_violin", "celltype_length", "footprint_length"),
    "chromosome_density": ("chromosome_counts",),
    "motif_profile": ("motif_footprint_contrast", "motif_strand_mean_signal", "motif_strand_site_sets"),
    "motif_bound_rank": ("motif_bound_rank",),
    "representative_tn5": ("representative_tn5",),
    "position_score": ("position_score",),
    "motif_bound_distribution": ("motif_bound_distribution",),
    "motif_score_distribution": ("motif_score_distribution",),
    "motif_sequence_logo": ("motif_sequence_logo",),
    "group_tf": ("celltype_specificity",),
    "group_jaccard": ("footprint_jaccard",),
    "mds": ("footprint_jaccard",),
    "genetic_enrichment": ("phenotype_enrichment_heatmap",),
}

_PLOT_DATA_INPUT: dict[str, str] = {
    "caller_jaccard": "caller_jaccard_matrix",
    "group_jaccard": "group_jaccard_matrix",
    "mds": "mds_coordinates",
    "group_tf": "specificity_table",
    "motif_profile": "motif_profile",
    "occupancy_hexbin": "occupancy_xy",
    "lineage_composition": "composition_table",
    "upset": "upset_counts",
    "chromosome_density": "chromosome_table",
    "depth_metrics": "depth_table",
    "runtime_memory": "resource_table",
    "footprint_count": "count_table",
    "genetic_enrichment": "enrichment_table",
}

_PAPER_TOOLS = {"plot_gwas_enrichment", "plot_method_overview", "plot_accuracy_robustness_scalability"}

_BATCH_TOOLS = {"summarize_run", "plot_benchmark"}


_RECORDED_SOURCES: dict[str, tuple[str, ...]] = {
    "footprint_count": ("run_dir", "footprint_bed", "bed", "count_table"),
    "length_ridge": ("run_dir", "footprint_bed", "length_hist"),
    "chromosome_density": ("run_dir", "footprint_bed", "chromosome_table"),
    "position_score": ("run_dir", "footprint_bed"),
    "representative_tn5": ("run_dir", "footprint_bed", "bam"),
    "motif_bound_rank": ("bindetect_results", "footprint_bed"),
    "motif_bound_distribution": ("bindetect_results",),
    "motif_score_distribution": ("bindetect_results",),
    "motif_sequence_logo": ("motif_logo",),
    "motif_profile": ("motif_profile",),
    "group_jaccard": ("group_beds", "group_jaccard_matrix", "class_table"),
    "mds": ("group_beds", "mds_coordinates"),
    "group_tf": ("motif_annotation", "specificity_table", "group_beds"),
    "genetic_enrichment": ("enrichment_table", "enrichment"),
    "depth_metrics": ("evaluate_run_dir", "evaluate_metrics", "depth_table"),
    "upset": ("caller_beds", "method_beds"),
    "lineage_composition": ("group_annotations", "motif_annotation"),
    "caller_jaccard": ("caller_jaccard_matrix",),
    "occupancy_hexbin": ("occupancy_table",),
}


def _stamp_sources(delivery: dict[str, Any], artifacts: dict[str, Any]) -> None:
    """Replace catalog field names with paths this phase actually recorded."""
    for row in delivery.get("figures") or []:
        if not isinstance(row, dict):
            continue
        found: list[str] = []
        for key in _RECORDED_SOURCES.get(str(row.get("category") or ""), ()):
            value = artifacts.get(key)
            if isinstance(value, str) and value.strip():
                found.append(value.strip())
            elif isinstance(value, list):
                found.extend(str(item) for item in value if str(item).strip())
        if found:
            row["source_artifacts"] = found


def _task_executor(executor: Any) -> Any:
    if executor is not None:
        return executor
    from .config import ExecutionConfig
    from .executor import Executor
    return Executor(ExecutionConfig())


def _keep_matching_executor(supplied: Any, bound: Any) -> Any:
    """Keep a caller-supplied executor when it already matches the bound identity.

    When bind has no confirmed executor_id (no task execution record / registry
    hit), keep the supplied object — tests and callers may pass a live Executor.
    """
    if supplied is None:
        return bound
    if bound is None:
        return supplied
    left = getattr(supplied, "cfg", None)
    right = getattr(bound, "cfg", None)
    if left is None:
        return bound
    if right is None:
        return supplied
    bound_id = str(getattr(right, "executor_id", "") or "").strip()
    bound_mode = str(getattr(right, "mode", "") or "").strip()
    if not bound_id:
        return supplied
    same_id = str(getattr(left, "executor_id", "") or "").strip() == bound_id
    same_mode = str(getattr(left, "mode", "") or "").strip() == bound_mode
    return supplied if same_id and same_mode else bound


def figure_host_name(executor: Any) -> str:
    from .figure_artifacts import figure_host_of
    return figure_host_of(executor)


def _task_id_of(manifest: dict[str, Any]) -> str:
    task = str(manifest.get("task_id") or "").strip()
    if task:
        return task
    try:
        from .context_manager import bound_task_id

        return str(bound_task_id() or "").strip()
    except Exception:
        return ""


def _local_task_figure_dir(manifest: dict[str, Any], *, create: bool = True) -> str | None:
    """Control-plane figures directory under the task archive. Never a run results_summary."""
    task_id = _task_id_of(manifest)
    if not task_id:
        return None
    try:
        from .context_manager import default_manager, require_task_id

        manager = default_manager()
        safe = require_task_id(task_id)
        run_id = str(manifest.get("run_id") or "delivery").strip() or "delivery"
        base = manager.store.directory / "tasks" / safe / "runs" / run_id / "delivery"
        figures = base / "figures"
        if create:
            manager.store.ensure()
            figures.mkdir(parents=True, exist_ok=True)
        return str(figures)
    except Exception:
        return None


def _is_local_archive_path(path: str) -> bool:
    text = str(path or "").replace("\\", "/")
    if not text:
        return False
    markers = (
        "/.local/share/yeti-mcp/",
        "/yeti-mcp/state/records/",
        # Rejected as a remote delivery root. Not a YETI task ledger.
        "/Library/Application Support/Cursor/AgentStores/",
    )
    return any(marker in text for marker in markers)


def task_recorded_executor_id(manifest: dict[str, Any]) -> str:
    """Executor id from the task execution record. Not from execution_session.local.json."""
    block = manifest.get("execution") if isinstance(manifest.get("execution"), dict) else {}
    recorded = manifest.get("execution_result") if isinstance(manifest.get("execution_result"), dict) else {}
    return str(
        recorded.get("executor_id")
        or block.get("executor_id")
        or manifest.get("executor_id")
        or ""
    ).strip()


def load_executor_registry(registry: Any = None) -> dict[str, Any]:
    """Return ``{executor_id: entry}``. A mapping argument is used as-is."""
    if isinstance(registry, dict):
        body = registry.get("executors") if isinstance(registry.get("executors"), dict) else registry
        if all(isinstance(value, dict) for value in body.values()):
            return {str(key): dict(value) for key, value in body.items()}
    try:
        from .hpc_client import _host_executors_file
        import json

        path = Path(_host_executors_file())
        if not path.is_file():
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
        entries = payload.get("executors") if isinstance(payload, dict) else None
        if not isinstance(entries, dict):
            return {}
        return {str(key): dict(value) for key, value in entries.items() if isinstance(value, dict)}
    except Exception:
        return {}


def lookup_executor_entry(executor_id: str, registry: Any = None) -> dict[str, Any] | None:
    eid = str(executor_id or "").strip()
    if not eid:
        return None
    entries = load_executor_registry(registry)
    entry = entries.get(eid)
    if isinstance(entry, dict):
        found = dict(entry)
        found.setdefault("executor_id", eid)
        return found
    return None


def resolve_figure_execution_context(
    manifest: dict[str, Any],
    *,
    cfg: Any = None,
    executor: Any = None,
    registry: Any = None,
) -> dict[str, Any]:
    """Restore the task Executor and its runs_root for figure delivery.

    Task ``execution_result.executor_id`` wins over a saved local session file.
    Mode comes only from a confirmed Executor entry or an already confirmed
    ``ExecutionConfig.mode`` — never from the id string alone.
    """
    recorded_id = task_recorded_executor_id(manifest)
    cfg_mode = ""
    cfg_eid = ""
    cfg_root = ""
    if cfg is not None:
        execution = getattr(cfg, "execution", None)
        cfg_mode = str(getattr(execution, "mode", "") or "").strip()
        cfg_eid = str(getattr(execution, "executor_id", "") or "").strip()
        cfg_root = str(getattr(cfg, "runs_root", "") or "").strip()
    if executor is not None and hasattr(executor, "cfg"):
        ex_cfg = executor.cfg
        if not cfg_mode:
            cfg_mode = str(getattr(ex_cfg, "mode", "") or "").strip()
        if not cfg_eid:
            cfg_eid = str(getattr(ex_cfg, "executor_id", "") or "").strip()

    # Task execution_result wins; otherwise use a confirmed Config/Executor id.
    # Never invent mode from the id string — only registry transport or confirmed mode.
    eid = recorded_id or cfg_eid
    entry = lookup_executor_entry(eid, registry) if eid else None
    mode = ""
    runs_root = ""
    scheduler = ""
    if entry is not None:
        transport = str(entry.get("transport") or "").strip().lower()
        if transport == "ssh":
            mode = "ssh"
        elif transport == "local":
            mode = "local"
        runs_root = str(entry.get("work_dir") or entry.get("runs_root") or "").strip().rstrip("/")
        scheduler = str(entry.get("scheduler") or "").strip()
        eid = str(entry.get("executor_id") or eid).strip()
    if not mode and cfg_mode in {"local", "ssh"} and (not recorded_id or cfg_eid == recorded_id or not cfg_eid):
        # Confirmed config for this same executor. Do not keep a foreign session host.
        mode = cfg_mode
    if recorded_id and cfg_eid and cfg_eid != recorded_id:
        # A local session file named another executor. Ignore its mode/root.
        if entry is None:
            mode = ""
            runs_root = ""
        cfg_root = ""
    if not runs_root and mode == "local":
        runs_root = cfg_root
    if not runs_root and mode == "ssh" and cfg_eid == eid:
        runs_root = cfg_root
    if mode not in {"local", "ssh"}:
        mode = ""
    return {
        "executor_id": eid,
        "execution_mode": mode,
        "runs_root": runs_root,
        "scheduler": scheduler,
        "registry_entry": entry,
        "source": "execution_result" if recorded_id else ("config" if eid else ""),
    }


def bind_figure_execution_context(
    cfg: Any,
    manifest: dict[str, Any],
    *,
    registry: Any = None,
    executor: Any = None,
) -> tuple[Any, Any, str]:
    """Attach the task Executor and runs_root onto a config copy for settle.

    Returns ``(cfg, executor, error)``. Does not read identity from
    ``execution_session.local.json``.
    """
    import copy

    from .config import ExecutionConfig
    from .executor import Executor

    ctx = resolve_figure_execution_context(
        manifest, cfg=cfg, executor=executor, registry=registry,
    )
    eid = str(ctx.get("executor_id") or "").strip()
    mode = str(ctx.get("execution_mode") or "").strip()
    runs_root = str(ctx.get("runs_root") or "").strip()
    if eid and not mode:
        return cfg, Executor(ExecutionConfig()), (
            f"executor {eid} has no confirmed local/ssh mode in the registry"
        )
    if mode == "ssh" and not runs_root:
        return cfg, Executor(ExecutionConfig(mode="ssh", executor_id=eid)), (
            "remote figure delivery requires the executor runs_root"
        )
    if cfg is None:
        bound: Any = SimpleNamespace(
            runs_root=runs_root,
            execution=ExecutionConfig(
                mode=mode or "local",
                executor_id=eid,
                scheduler=str(ctx.get("scheduler") or "none") or "none",
            ),
        )
    else:
        bound = copy.copy(cfg)
        execution = getattr(cfg, "execution", None)
        if execution is not None:
            try:
                bound.execution = copy.copy(execution)
            except Exception:
                bound.execution = ExecutionConfig()
        else:
            bound.execution = ExecutionConfig()
        if mode:
            bound.execution.mode = mode
        if eid:
            bound.execution.executor_id = eid
        if ctx.get("scheduler"):
            bound.execution.scheduler = str(ctx["scheduler"])
        if runs_root:
            bound.runs_root = runs_root
    executor = Executor(bound.execution)
    return bound, executor, ""


def ensure_figure_delivery_dir(
    manifest: dict[str, Any],
    *,
    cfg: Any = None,
    figure_host: str = "",
    runs_root: str = "",
    create: bool = True,
) -> dict[str, Any]:
    """Return a task-owned figures directory and register ``session_dir`` when needed.

    Prefer an already registered ``session_dir/figures``. When that is missing,
    create an isolated directory through the existing task session layout. A
    caller run's ``results_summary`` is never used as the delivery root.
    Remote hosts require the Executor ``runs_root``; the local task archive is
    never used as a remote outdir.
    """
    host = str(figure_host or "")
    session = str(manifest.get("session_dir") or "").strip()
    created = False
    root = str(runs_root or getattr(cfg, "runs_root", "") or "").strip().rstrip("/")
    if host == "remote":
        if not root:
            return {"ok": False, "error": "remote figure delivery requires the executor runs_root"}
        if session:
            if _is_local_archive_path(session):
                return {
                    "ok": False,
                    "error": "registered session_dir is a local archive path; "
                    "remote figure delivery requires the executor runs_root",
                }
            if not (session == root or session.startswith(root + "/")):
                return {
                    "ok": False,
                    "error": "registered session_dir is outside the executor runs_root",
                }
        elif not _task_id_of(manifest):
            return {"ok": False, "error": "figure delivery requires a registered task_id or session_dir"}
        else:
            from .workflow_autopilot import session_dir as autopilot_session_dir

            run_key = str(manifest.get("run_id") or "figure-delivery").strip() or "figure-delivery"
            try:
                bound_cfg = cfg
                if bound_cfg is None or str(getattr(bound_cfg, "runs_root", "") or "").rstrip("/") != root:
                    bound_cfg = SimpleNamespace(runs_root=root, execution=getattr(cfg, "execution", None))
                session = autopilot_session_dir(bound_cfg, f"delivery-{run_key}", task_id=_task_id_of(manifest))
            except Exception as exc:
                return {"ok": False, "error": f"figure delivery could not register session_dir: {exc}"}
            if create:
                manifest["session_dir"] = session
            created = True
            if create:
                try:
                    Path(session).mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
    elif not session:
        task_id = _task_id_of(manifest)
        if not task_id:
            return {"ok": False, "error": "figure delivery requires a registered task_id or session_dir"}
        if cfg is None and not root:
            try:
                from .config import ActiveConfig

                cfg = ActiveConfig()
            except Exception:
                cfg = None
        if not root:
            root = str(getattr(cfg, "runs_root", "") or "").strip().rstrip("/") if cfg is not None else ""
        if root:
            from .workflow_autopilot import session_dir as autopilot_session_dir

            run_key = str(manifest.get("run_id") or "figure-delivery").strip() or "figure-delivery"
            try:
                bound_cfg = cfg if cfg is not None else SimpleNamespace(runs_root=root)
                if str(getattr(bound_cfg, "runs_root", "") or "").rstrip("/") != root:
                    bound_cfg = SimpleNamespace(runs_root=root, execution=getattr(cfg, "execution", None))
                session = autopilot_session_dir(bound_cfg, f"delivery-{run_key}", task_id=task_id)
            except Exception as exc:
                return {"ok": False, "error": f"figure delivery could not register session_dir: {exc}"}
            if create:
                manifest["session_dir"] = session
            created = True
            if create:
                try:
                    Path(session).mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
        else:
            local = _local_task_figure_dir(manifest, create=create)
            if not local:
                return {"ok": False, "error": "figure delivery requires runs_root or a task archive"}
            session = str(Path(local).parent)
            if create:
                manifest["session_dir"] = session
            created = True
    delivery = str(Path(session) / "figures")
    if host == "remote" and _is_local_archive_path(delivery):
        return {
            "ok": False,
            "error": "remote figure delivery_dir resolved to a local archive path",
        }
    if create:
        try:
            Path(delivery).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return_dir = delivery
    if host == "remote":
        local = _local_task_figure_dir(manifest, create=create)
        if local:
            return_dir = local
    if "results_summary" in Path(delivery).parts:
        return {"ok": False, "error": "figure delivery must not use a run results_summary directory"}
    return {
        "ok": True,
        "session_dir": session,
        "delivery_dir": delivery,
        "figure_return_dir": return_dir,
        "created": created,
        "runs_root": root,
    }


def execution_identity_of(
    manifest: dict[str, Any],
    executor: Any = None,
    *,
    cfg: Any = None,
    registry: Any = None,
) -> dict[str, str]:
    """Executor identity from the task execution record. Mode is not invented."""
    ctx = resolve_figure_execution_context(
        manifest, cfg=cfg, executor=executor, registry=registry,
    )
    eid = str(ctx.get("executor_id") or "").strip()
    mode = str(ctx.get("execution_mode") or "").strip()
    if not eid and executor is not None:
        cfg = getattr(executor, "cfg", None)
        from .executor import remote_executor_id

        cfg_mode = str(getattr(cfg, "mode", "") or "").strip()
        if cfg_mode == "ssh":
            eid = str(remote_executor_id(cfg) or getattr(cfg, "executor_id", "") or "").strip()
            mode = mode or "ssh"
        elif cfg_mode == "local":
            eid = str(getattr(cfg, "executor_id", "") or "").strip()
            mode = mode or "local"
    if mode not in {"local", "ssh"}:
        mode = ""
    return {
        "executor_id": eid,
        "execution_mode": mode,
        "task_id": _task_id_of(manifest) or str(manifest.get("task_id") or "").strip(),
        "run_id": str(manifest.get("run_id") or "").strip(),
        "runs_root": str(ctx.get("runs_root") or "").strip(),
    }


def _string_inputs(manifest: dict[str, Any]) -> dict[str, str]:
    user = manifest.get("user_inputs") if isinstance(manifest.get("user_inputs"), dict) else {}
    paths = user.get("paths") if isinstance(user.get("paths"), dict) else {}
    inputs: dict[str, str] = {}
    for source in (user, paths):
        for key, value in source.items():
            if isinstance(value, str) and value.strip():
                inputs[str(key)] = value.strip()
    return inputs


def _reindex(delivery: dict[str, Any]) -> dict[str, Any]:
    rows = delivery.get("figures") or []
    delivery["pending"] = [row["category"] for row in rows if row.get("execution") == "pending"]
    delivery["generated"] = [row["category"] for row in rows if row.get("execution") == "generated"]
    delivery["reused"] = [row["category"] for row in rows if row.get("execution") == "reused"]
    delivery["failed"] = [row["category"] for row in rows if row.get("execution") == "failed"]
    delivery["held"] = [row["category"] for row in rows if row.get("delivery") == "held"]
    delivery["not_implemented"] = [
        row["category"] for row in rows if row.get("decision") == "not_implemented"
    ]
    delivery["blocked"] = [row["category"] for row in rows if row.get("decision") == "blocked"]
    delivery["analysis_ok"] = True
    delivery["ok"] = True
    return delivery


def _delivery_identity(record: dict[str, Any] | None) -> tuple[str, str]:
    if not isinstance(record, dict):
        return "", ""
    return (
        str(record.get("task_id") or "").strip(),
        str(record.get("run_id") or "").strip(),
    )


def carry_completed(delivery: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
    """Keep a figure already generated for this same task and run.

    A previous delivery from another task or run is not evidence. A file path
    alone does not attach that figure. Failed figures stay eligible.
    """
    current_task, current_run = _delivery_identity(delivery)
    prior_task, prior_run = _delivery_identity(previous if isinstance(previous, dict) else None)
    if (current_task or prior_task) and current_task != prior_task:
        return _reindex(delivery)
    if (current_run or prior_run) and current_run != prior_run:
        return _reindex(delivery)
    old_rows = (previous or {}).get("figures") if isinstance(previous, dict) else None
    old = {row.get("category"): row for row in old_rows or [] if isinstance(row, dict)}
    for row in delivery.get("figures") or []:
        prev = old.get(row.get("category"))
        if not prev:
            continue
        figure = str(prev.get("figure") or "")
        if prev.get("execution") in {"generated", "reused"} and figure and row.get("decision") != "not_implemented":
            row["decision"] = "reuse"
            row["execution"] = "reused"
            row["delivery"] = "delivered"
            row["figure"] = figure
            row["error"] = ""
            row["reason"] = "already generated"
    return _reindex(delivery)


def _batch_key(row: dict[str, Any]) -> str:
    tool = str(row.get("tool") or "unknown")
    if tool in _BATCH_TOOLS:
        return tool
    return f"{tool}:{row.get('category')}"


def summarize_outdir_for_delivery(delivery_dir: str) -> str:
    """Map the figure delivery root onto ``run_summary``'s outdir.

    ``run_summary.py`` always writes PNGs under ``{outdir}/figures``. The
    delivery root is already that ``figures`` directory, so the summary root
    is its parent. Plotters that write files directly into ``outdir`` keep
    ``delivery_dir`` itself.
    """
    root = str(delivery_dir or "").strip().rstrip("/")
    if not root:
        return ""
    path = Path(root)
    if path.name == "figures":
        return str(path.parent)
    return root


def _path_in_dir(path: str, root: str) -> bool:
    text = str(path or "").replace("\\", "/").rstrip("/")
    base = str(root or "").replace("\\", "/").rstrip("/")
    if not text or not base:
        return False
    return text == base or text.startswith(base + "/")


# Panels summarize_run already draws. They are recorded only when this call's
# path is inside the current delivery root.
_SIGNAL_PROFILE_FILES = {
    "top_footprint_profile": "top_footprint_profile.png",
    "mean_signal_profile": "mean_signal_profile.png",
}


def _signal_profile_candidates(category: str, filename: str, result: dict[str, Any]) -> list[str]:
    found: list[str] = []
    figures = [str(item) for item in result.get("figures") or [] if item]
    for fig in figures:
        if Path(fig).name == filename:
            found.append(fig)
    panels = result.get("panels") if isinstance(result.get("panels"), dict) else {}
    value = panels.get(category)
    if isinstance(value, str) and Path(value).name == filename:
        found.append(value.strip())
    elif isinstance(value, dict):
        nested = str(value.get("path") or value.get("figure") or "").strip()
        if nested and Path(nested).name == filename:
            found.append(nested)
    return found


def signal_profile_rows(result: dict[str, Any], inputs: dict[str, Any]) -> list[dict[str, Any]]:
    """Register signal profiles produced by this summarize call.

    A same-named file outside the current delivery root is not claimed.
    A missing panel adds no generated row.
    """
    delivery_dir = str(inputs.get("delivery_dir") or "").strip()
    if not delivery_dir:
        return []
    notes = {
        "top_footprint_profile": (
            "Coverage of the highest-scoring footprint, with the called interval shaded. "
            "summarize_run draws it when a BAM and a scored BED are available."
        ),
        "mean_signal_profile": (
            "Mean centered signal of the highest-scoring footprints. "
            "summarize_run draws it from the same BAM scan as the top-footprint profile."
        ),
    }
    rows: list[dict[str, Any]] = []
    for category, filename in _SIGNAL_PROFILE_FILES.items():
        figure = ""
        for candidate in _signal_profile_candidates(category, filename, result):
            if _path_in_dir(candidate, delivery_dir):
                figure = candidate
                break
        if not figure:
            continue
        rows.append({
            "category": category,
            "decision": "ready",
            "tool": "summarize_run",
            "execution": "generated",
            "delivery": "delivered",
            "figure": figure,
            "error": "",
            "reason": notes[category],
            "description": notes[category],
            "interpretation": notes[category],
            "generation_method": "summarize_run",
            "limitations": "Drawn only when this call returns the panel inside the current delivery root.",
            "analysis_stage": "caller",
            "source_artifacts": [figure],
            "executor_id": str(inputs.get("executor_id") or ""),
            "figure_host": str(inputs.get("figure_host") or ""),
        })
    return rows


def _request_for(tool: str, rows: list[dict[str, Any]], inputs: dict[str, Any]) -> dict[str, Any]:
    categories = [row["category"] for row in rows]
    if tool in _PAPER_TOOLS:
        return {"tool": tool, "categories": categories, "hold": "paper figure scripts are not called by the workflow"}
    delivery_dir = str(inputs.get("delivery_dir") or "").strip()
    if tool == "summarize_run":
        run_dir = str(inputs.get("run_dir") or "")
        if not run_dir:
            return {"tool": tool, "categories": categories, "hold": "run_dir is not known yet"}
        if not delivery_dir:
            return {"tool": tool, "categories": categories, "hold": "figure delivery directory is not registered"}
        request: dict[str, Any] = {
            "tool": tool,
            "categories": categories,
            "run_dir": run_dir,
            "outdir": summarize_outdir_for_delivery(delivery_dir),
        }
        for key in ("motif_dir", "footprint_dir", "enrichment", "bed", "bam", "motif_db"):
            if isinstance(inputs.get(key), str) and str(inputs.get(key)).strip():
                request[key] = inputs[key]
        if isinstance(inputs.get("enrichment_table"), str) and inputs["enrichment_table"].strip() and "enrichment" not in request:
            request["enrichment"] = inputs["enrichment_table"]
        if isinstance(inputs.get("motif_profile"), str) and inputs["motif_profile"].strip():
            request["motif_footprint_contrast_tsv"] = inputs["motif_profile"]
        if isinstance(inputs.get("footprint_bed"), str) and inputs["footprint_bed"].strip() and "bed" not in request:
            request["bed"] = inputs["footprint_bed"]
        return request
    if tool == "plot_benchmark":
        run_dir = str(inputs.get("evaluate_run_dir") or "")
        if not run_dir:
            return {"tool": tool, "categories": categories, "hold": "evaluate run directory is not recorded"}
        if not delivery_dir:
            return {"tool": tool, "categories": categories, "hold": "figure delivery directory is not registered"}
        return {
            "tool": tool,
            "categories": categories,
            "run_dirs": [run_dir],
            "outdir": delivery_dir,
        }
    if tool == "plot_length_ridges":
        hist = str(inputs.get("length_hist") or "")
        if not hist:
            return {"tool": tool, "categories": categories, "hold": "length_hist is not recorded"}
        request = {"tool": tool, "categories": categories, "hist": hist, "category": categories[0]}
        if delivery_dir:
            request["outdir"] = delivery_dir
        return request
    if tool == "plot_interval_jaccard":
        matrix = str(inputs.get("group_jaccard_matrix") or "")
        if not matrix:
            return {"tool": tool, "categories": categories, "hold": "group_jaccard_matrix is not recorded"}
        request = {"tool": tool, "categories": categories, "matrices": [f"matrix={matrix}"]}
        classes = str(inputs.get("class_table") or "")
        if classes:
            request["classes"] = [f"matrix={classes}"]
        if delivery_dir:
            request["outdir"] = delivery_dir
        return request
    if tool == "plot_upset":
        beds = str(inputs.get("caller_beds") or inputs.get("method_beds") or "")
        if not beds:
            return {"tool": tool, "categories": categories, "hold": "caller_beds is not recorded"}
        request = {"tool": tool, "categories": categories, "beds": beds, "category": "upset"}
        if delivery_dir:
            request["outdir"] = delivery_dir
        elif inputs.get("outdir"):
            request["outdir"] = inputs["outdir"]
        if not request.get("outdir"):
            return {"tool": tool, "categories": categories, "hold": "figure delivery directory is not registered"}
        return request
    if tool == "plot_lineage_composition":
        annotations = str(inputs.get("group_annotations") or inputs.get("motif_annotation") or "")
        if not annotations:
            return {"tool": tool, "categories": categories, "hold": "group_annotations is not recorded"}
        request = {
            "tool": tool, "categories": categories, "annotations": annotations,
            "category": "lineage_composition", "mode": "both",
        }
        if delivery_dir:
            request["outdir"] = delivery_dir
        elif inputs.get("outdir"):
            request["outdir"] = inputs["outdir"]
        if not request.get("outdir"):
            return {"tool": tool, "categories": categories, "hold": "figure delivery directory is not registered"}
        return request
    if tool == "plot_data":
        category = categories[0]
        key = _PLOT_DATA_INPUT.get(category, "")
        path = str(inputs.get(key) or "")
        if not path:
            return {"tool": tool, "categories": categories, "hold": f"{key or 'input'} is not recorded"}
        kind = "bar"
        mask = False
        vmax = None
        if category in {"caller_jaccard", "group_jaccard", "group_tf", "genetic_enrichment"}:
            kind = "heatmap"
        elif category == "occupancy_hexbin":
            kind = "hexbin"
        elif category in {"motif_profile", "depth_metrics"}:
            kind = "line"
        elif category == "mds":
            kind = "scatter"
        if category in {"caller_jaccard", "group_jaccard"}:
            mask = True
            vmax = 98
        request = {
            "tool": tool,
            "categories": categories,
            "category": category,
            "input": path,
            "kind": kind,
            "mask_diagonal": mask,
            "vmax_percentile": vmax,
            "out_name": f"figure_{category}",
        }
        if delivery_dir:
            request["outdir"] = delivery_dir
        return request
    return {"tool": tool, "categories": categories, "hold": f"no workflow request for {tool}"}


def _figure_for(category: str, result: dict[str, Any]) -> str:
    panels = result.get("panels") if isinstance(result.get("panels"), dict) else {}
    figures = [str(item) for item in result.get("figures") or [] if item]
    for key in _SUMMARIZE_PANELS.get(category, ()):
        if not panels.get(key):
            continue
        for fig in figures:
            if key in fig.rsplit("/", 1)[-1]:
                return fig
        value = panels.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            nested = str(value.get("path") or value.get("figure") or "").strip()
            if nested:
                return nested
    return ""


def _skip_reason(category: str, result: dict[str, Any]) -> str:
    skipped = result.get("skipped") or []
    keys = _SUMMARIZE_PANELS.get(category, ())
    for item in skipped:
        text = str(item)
        if any(key in text for key in keys):
            return text
    return ""


def _mark_generated(row: dict[str, Any], figure: str) -> None:
    row["execution"] = "generated"
    row["delivery"] = "delivered"
    row["figure"] = figure
    row["error"] = ""


def _mark_failed(row: dict[str, Any], error: str) -> None:
    row["execution"] = "failed"
    row["delivery"] = "failed"
    row["error"] = error or "figure tool failed"


def _assign(tool: str, rows: list[dict[str, Any]], result: dict[str, Any]) -> None:
    ok = bool(result.get("ok"))
    error = str(result.get("error") or "figure tool failed")
    if tool == "summarize_run":
        for row in rows:
            figure = _figure_for(row["category"], result)
            if figure:
                _mark_generated(row, figure)
                continue
            if ok:
                reason = _skip_reason(row["category"], result) or "not produced by this call"
                row["decision"] = "blocked"
                row["execution"] = "not_run"
                row["delivery"] = "not_delivered"
                row["error"] = reason
                row["reason"] = reason
                continue
            _mark_failed(row, error)
        return
    figure = str(result.get("figure") or "")
    if not figure:
        figures = [str(item) for item in result.get("figures") or [] if item]
        figure = figures[0] if figures else ""
    for row in rows:
        if ok and figure:
            _mark_generated(row, figure)
        elif ok:
            _mark_failed(row, "tool returned no figure")
        else:
            _mark_failed(row, error)


def _return_remote_figures(rows: list[dict[str, Any]], executor: Any, dest: str) -> None:
    """Copy generated figures back with the executor. The remote path is not opened here."""
    for row in rows:
        if row.get("execution") != "generated":
            continue
        remote = str(row.get("figure") or "")
        row["executor_figure"] = remote
        if executor is None or not hasattr(executor, "fetch_file") or not dest:
            row["figure"] = ""
            row["execution"] = "failed"
            row["delivery"] = "failed"
            row["error"] = "remote figure was not returned from the executor"
            continue
        result, local = executor.fetch_file(remote, dest)
        if not getattr(result, "ok", False) or not local:
            row["figure"] = ""
            row["execution"] = "failed"
            row["delivery"] = "failed"
            row["error"] = str(getattr(result, "stderr", "") or "figure was not returned from the executor")
            continue
        row["figure"] = str(local)


def execute_pending(delivery: dict[str, Any], runner, executor: Any = None) -> dict[str, Any]:
    """Call each pending tool once per batch. A tool success updates only the figures it returned."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in delivery.get("figures") or []:
        if row.get("execution") == "pending":
            groups.setdefault(_batch_key(row), []).append(row)
    inputs = delivery.get("inputs") if isinstance(delivery.get("inputs"), dict) else {}
    calls: list[dict[str, Any]] = []
    for rows in groups.values():
        tool = str(rows[0].get("tool") or "unknown")
        request = _request_for(tool, rows, inputs)
        categories = [row["category"] for row in rows]
        host = str(inputs.get("figure_host") or "")
        if host:
            request["figure_host"] = host
        if inputs.get("executor_id"):
            request["executor_id"] = inputs["executor_id"]
        if request.get("hold"):
            reason = str(request["hold"])
            for row in rows:
                row["decision"] = "blocked"
                row["execution"] = "not_run"
                row["delivery"] = "not_delivered"
                row["error"] = reason
                row["reason"] = reason
            calls.append({
                "tool": tool, "categories": categories, "ok": False,
                "called": False, "error": reason,
            })
            continue
        try:
            result = runner(tool, request) or {}
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
        if not isinstance(result, dict):
            result = {"ok": False, "error": "figure tool returned a non-object"}
        calls.append({
            "tool": tool,
            "categories": categories,
            "ok": bool(result.get("ok")),
            "called": True,
            "error": str(result.get("error") or ""),
        })
        _assign(tool, rows, result)
        if tool == "summarize_run":
            extra = signal_profile_rows(result, inputs)
            if extra:
                delivery.setdefault("figures", []).extend(extra)
                rows.extend(extra)
        if str(inputs.get("figure_host") or "") == "remote":
            _return_remote_figures(rows, executor, str(inputs.get("figure_return_dir") or ""))
    delivery["calls"] = calls
    delivery["draws"] = any(call.get("called") for call in calls)
    return _reindex(delivery)


def settle_figures(manifest: dict[str, Any], phase: str, phase_ok: bool, runner,
                   previous: dict[str, Any] | None = None,
                   inputs: dict[str, Any] | None = None,
                   executor: Any = None,
                   cfg: Any = None,
                   registry: Any = None) -> dict[str, Any]:
    """Refresh the plan, keep completed figures, and draw what this phase made ready.

    A failed phase is not drawn. A figure-tool error stays on that figure.
    """
    recorded = {}
    for key, value in (inputs or {}).items():
        if isinstance(value, str) and value.strip():
            recorded[str(key)] = value.strip()
        elif isinstance(value, (list, tuple)) and any(str(item).strip() for item in value):
            recorded[str(key)] = [str(item).strip() for item in value if str(item).strip()]
        elif key == "n_groups" and isinstance(value, int) and value > 0:
            recorded["n_groups"] = value
        elif key == "artifacts_scanned" and value is True:
            recorded["artifacts_scanned"] = True
    bound_cfg, bound_executor, bind_error = bind_figure_execution_context(
        cfg, manifest, registry=registry, executor=executor,
    )
    if not bind_error:
        cfg = bound_cfg
        executor = _keep_matching_executor(executor, bound_executor)
    delivery = refresh_delivery(
        manifest, phase, phase_ok, recorded=recorded,
        executor=executor, cfg=cfg, registry=registry,
    )
    delivery = carry_completed(delivery, previous)
    if not phase_ok or runner is None:
        delivery["draws"] = False
        delivery["calls"] = []
        return delivery
    try:
        return execute_pending(delivery, runner, executor=executor)
    except Exception as exc:
        for row in delivery.get("figures") or []:
            if row.get("execution") == "pending":
                _mark_failed(row, str(exc))
        delivery["draws"] = False
        delivery["execution_error"] = str(exc)
        return _reindex(delivery)

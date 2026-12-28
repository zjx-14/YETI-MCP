"""Two plan majors: environment setup, then preprocessing.

The listed plan keeps a step only when that step will run. A finished step,
or a step that will be skipped, is not part of the plan list. Execution can
still perform the remaining tools in one setup job; the plan does not merge
the two majors into one step.
"""

from __future__ import annotations

from typing import Any

# Install and configure the execution environment.
ENVIRONMENT_TOOLS = frozenset({
    "plan_docker_environment",
    "plan_apptainer_environment",
    "install_remote_apptainer",
    "plan_workdir",
    "plan_setup_environment",
    "run_setup_environment",
    "sync_drivers",
    "pull_container_images",
})

# Data and reference preparation before calling.
PREPROCESS_TOOLS = frozenset({
    "prepare_demo",
    "fetch_benchmark_data",
    "search_then_download",
    "check_run_readiness",
    "ensure_references",
    "ensure_hint_rgtdata",
    "bootstrap_scprinter_offline_cache",
    "ensure_scprinter_cache",
    "build_peakseq_mapdir",
    "ensure_fimo",
    "ensure_cell_tf_list",
    "plan_fimo_cache_staging",
    "stage_benchmark_fimo_cache",
    "plan_evaluate_ground_truth",
    "stage_benchmark_reference_set",
    "import_evaluate_reference_set_cache",
    "plan_chip_union_staging",
    "stage_benchmark_chip_unions",
    "import_chip_union_beds",
    "prepare_run",
})

PREP_STAGE_IDS = frozenset({
    "preprocess",
    "prep_chain",
    "scatac_pseudobulk",
    "bedpe_pseudobulk",
    "peaks",
    "peaks_optional",
    "pseudocutsite",
    "deaminase_prep",
    "downsample",
})

MAJOR_ORDER = (
    "environment",
    "preprocess",
    "calling",
    "downstream",
    "motif",
    "evaluate",
    "mpbs_peak",
    "genetic",
    "ldsc",
    "gchromvar",
    "finemapping",
    "benchmark",
    "external_evaluate",
    "figures",
    "report",
)

MAJOR_LABELS = {
    "environment": "Environment setup",
    "preprocess": "Preprocessing",
    "calling": "Calling",
    "downstream": "Downstream",
    "motif": "Motif annotation",
    "evaluate": "Footprint evaluate",
    "mpbs_peak": "Peak MPBS",
    "genetic": "Genetic enrichment",
    "ldsc": "LDSC",
    "gchromvar": "g-chromVAR",
    "finemapping": "Fine-mapping",
    "benchmark": "Benchmark",
    "external_evaluate": "External evaluate",
    "figures": "Figures",
    "report": "Report",
}


def tool_name(row: dict[str, Any]) -> str:
    tool = str(row.get("tool") or "")
    if tool:
        return tool
    ident = str(row.get("id") or "")
    if ":" in ident:
        return ident.split(":", 1)[0]
    return ident


def is_prep_stage(stage: str) -> bool:
    return stage in PREP_STAGE_IDS or stage in PREPROCESS_TOOLS


def _already_present(row: dict[str, Any]) -> bool:
    if row.get("skipped") or row.get("reused"):
        return True
    note = str(row.get("note") or "").lower()
    return (
        "already present" in note
        or "already on the" in note
        or "do not download" in note
        or "nothing to download" in note
    )


def omit_from_plan(row: dict[str, Any], *, drop_finished: bool) -> bool:
    """True when the plan should not list this row.

    ``drop_finished`` is for the plan list. A later progress weight keeps a
    step that was on the signed plan and has since finished.
    """
    if row.get("needed") is False:
        return True
    if _already_present(row):
        return True
    state = str(row.get("state") or "").lower()
    if state in {"skipped", "skip"}:
        return True
    if drop_finished and state in {"done", "complete", "ok", "finished"}:
        return True
    if row.get("blocked"):
        return False
    hours = row.get("estimated_hours", row.get("hours"))
    if isinstance(hours, bool):
        return False
    if (
        isinstance(hours, (int, float))
        and float(hours) == 0
        and row.get("counted") is False
    ):
        return True
    return False


def major_id(row: dict[str, Any]) -> str:
    """Which major step this row belongs to."""
    tool = tool_name(row)
    sid = str(row.get("id") or tool).split(":", 1)[0]
    if tool in ENVIRONMENT_TOOLS or sid in ENVIRONMENT_TOOLS:
        return "environment"
    if is_prep_stage(tool) or is_prep_stage(sid):
        return "preprocess"
    if sid in {"motif", "motif_import", "annotation"} or tool in {"motif", "motif_import"}:
        return "motif"
    if sid in {"evaluate", "mpbs_peak"}:
        return sid
    if sid in {"ldsc", "gchromvar", "finemapping", "genetic"}:
        return sid
    if sid in {"figures", "report", "benchmark", "external_evaluate"}:
        return sid
    if tool == "run_downstream" or sid in {"downstream", "run_downstream"}:
        return "downstream"
    if tool == "submit_job" or sid == "submit_job" or row.get("kind") == "compute":
        return "calling"
    if sid.isdigit():
        return "calling"
    return sid or tool or "step"


def major_label(major: str, fallback: str = "") -> str:
    return MAJOR_LABELS.get(major) or fallback or major

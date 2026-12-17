"""Authorization classes for one tool call.

A frozen workflow plan is required for an Autopilot handoff and for a
submitting formal attempt. An independent preview does not need one.
Confirmation and ``dry_run`` decide a side effect. There is no process-wide
``ALLOW_SUBMIT`` switch. This module does not execute anything.
"""

from __future__ import annotations

# Starts the confirmed full workflow. Not an independent call.
AUTOPILOT_HANDOFF = frozenset({
    "plan_autonomous_workflow",
    "run_autonomous_workflow",
})

# One scientific step. The tool's own arguments decide whether it can run.
INDEPENDENT_SCIENCE = frozenset({
    "prepare_run",
    "run_downstream",
    "run_ldsc",
    "run_finemapping",
    "run_gchromvar",
    "run_gwas",
    "run_gwas_trait_scope",
    "run_peak_calling",
    "run_pseudocutsite",
    "run_deaminase_prep",
    "run_scatac_pseudobulk",
    "run_bedpe_pseudobulk",
    "run_downsample",
    "run_peaks_fimo",
    "benchmark_caller",
    "benchmark_naked",
    "benchmark_scbenchmark",
    "run_benchmark_preprocess",
})

# External effect. The tool's own confirmation or dry_run decides it.
EXTERNAL_SIDE_EFFECT = frozenset({
    "submit_job",
    "submit_code",
    "submit_local_script",
    "submit_remote_slurm_job",
    "fetch_benchmark_data",
    "ensure_references",
    "install_reference_bundle",
    "install_remote_apptainer",
    "sync_drivers",
    "pull_container_images",
    "run_setup_environment",
})

# These launch work when submit is true. Omitted submit is not this set's permission.
SUBMIT_WHEN_FLAG = frozenset({
    "benchmark_caller",
    "benchmark_naked",
    "benchmark_scbenchmark",
    "run_benchmark_preprocess",
    "run_downstream",
    "run_ldsc",
    "run_finemapping",
    "run_gchromvar",
    "run_gwas",
    "run_gwas_trait_scope",
    "run_peak_calling",
    "run_pseudocutsite",
    "run_deaminase_prep",
    "run_scatac_pseudobulk",
    "run_bedpe_pseudobulk",
    "run_downsample",
    "run_peaks_fimo",
})

# Remote command and file transfer. dry_run must stay true unless the process
# switch allows the effect.
REMOTE_EFFECT = frozenset({
    "execute_command",
    "sync_directory",
    "fetch_remote_file",
})

# Tool name to workflow stage. A confirmed plan covers only its own stages.
STAGE_TOOLS = {
    "caller": frozenset({"prepare_run", "submit_job", "benchmark_caller"}),
    "prep": frozenset({
        "run_peak_calling",
        "run_pseudocutsite",
        "run_deaminase_prep",
        "run_scatac_pseudobulk",
        "run_bedpe_pseudobulk",
        "run_downsample",
        "run_benchmark_preprocess",
    }),
    "motif": frozenset({"run_peaks_fimo", "run_downstream"}),
    "genetic": frozenset({
        "run_ldsc",
        "run_finemapping",
        "run_gchromvar",
        "run_gwas",
        "run_gwas_trait_scope",
    }),
}


def classify(name: str) -> str:
    """Return one authorization class. Unknown names are ordinary tool calls."""
    if name in AUTOPILOT_HANDOFF:
        return "autopilot_handoff"
    if name in EXTERNAL_SIDE_EFFECT or name in REMOTE_EFFECT:
        return "external_side_effect"
    if name in INDEPENDENT_SCIENCE:
        return "independent_execution"
    return "tool_call"


def frozen_plan_label(name: str) -> str:
    """How this tool relates to a frozen workflow plan.

    ``required`` is the Autopilot handoff. ``required_to_submit`` means a
    submitting call enters the formal attempt. ``not_required`` is a preview
    or a tool that does not execute a workflow stage.
    """
    if name in AUTOPILOT_HANDOFF:
        return "required"
    if name == "submit_job" or name in SUBMIT_WHEN_FLAG:
        return "required_to_submit"
    return "not_required"


def frozen_plan_required(name: str) -> bool:
    """True only when every call to this tool is the full-workflow handoff."""
    return frozen_plan_label(name) == "required"


def side_effect(name: str) -> str:
    if name in EXTERNAL_SIDE_EFFECT or name in REMOTE_EFFECT:
        return "external"
    if name in SUBMIT_WHEN_FLAG:
        return "submit_flag"
    return "none"


def process_submit_enabled() -> bool:
    """Side effects are not gated by ``ALLOW_SUBMIT``. The environment value is ignored."""
    return True


def effect_refused(tool: str) -> dict[str, object] | None:
    """There is no process-wide submit switch. Confirmation stays on the tool.

    Always returns None. ``tool`` is unused. Preview calls must not use this.
    """
    del tool
    return None


def stage_covered_by_plan(name: str, plan: dict | None) -> bool:
    """True when this tool is a stage of the confirmed plan.

    A plan with no stage list still covers the historical phase-tool set, so
    a full workflow cannot be re-run through those tools. An explicit stage
    list covers only those stages. An unrelated tool stays independent.
    """
    if name in AUTOPILOT_HANDOFF:
        return True
    if not isinstance(plan, dict):
        return False
    stages = plan.get("stages")
    if not isinstance(stages, list) or not stages:
        return any(name in tools for tools in STAGE_TOOLS.values())
    covered: set[str] = set()
    for stage in stages:
        covered |= STAGE_TOOLS.get(str(stage), frozenset())
    return name in covered

"""Submit gate and eval-time tool whitelist. Independent of which LLM is used."""

from __future__ import annotations

from typing import Any, Mapping

# Always a real submission or a download/install. No dry-run flag.
ALWAYS_SUBMIT = frozenset(
    {
        "submit_job",
        "fetch_benchmark_data",
        "ensure_references",
        "install_reference_bundle",
        "install_remote_apptainer",
        "sync_drivers",
        "pull_container_images",
        "run_setup_environment",
    }
)

# Kept equal to operation_auth.SUBMIT_WHEN_FLAG. Omitted submit is not a submit.
SUBMIT_FLAG = frozenset(
    {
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
    }
)

# Default dry_run is false, so an omitted flag is a submit.
DRY_RUN_TOOLS = frozenset(
    {"submit_code", "submit_local_script", "submit_remote_slurm_job"}
)

# Default dry_run is true. Only an explicit false is a submit.
PREVIEW_UNLESS_CONFIRMED = frozenset(
    {"execute_command", "sync_directory", "fetch_remote_file"}
)

# Tools the eval harness may expose. Writes that are not sbatch stay out.
EVAL_TOOLS = frozenset(
    {
        "list_callers",
        "describe_caller",
        "prompt_fixed_choice",
        "recommend_caller",
        "compare_callers",
        "inspect_inputs",
        "prepare_run",
        "list_benchmark_datasets",
        "server_config",
        "plan_container_images",
        "check_registry",
        "check_images",
        "job_health",
        "collect_results",
        "connect_hpc",
        "monitor_remote_slurm_job",
        "read_remote_log",
        "submit_code",
        "submit_local_script",
        "submit_remote_slurm_job",
    }
)

TOOL_KINDS = {
    "advise": [
        "list_callers",
        "describe_caller",
        "prompt_fixed_choice",
        "recommend_caller",
        "compare_callers",
        "inspect_inputs",
        "plan_cut_shift",
        "plan_genome_scope",
        "plan_method_config",
        "plan_peaks_source",
        "plan_tf_scope",
        "confirmation_policy",
        "server_config",
        "check_registry",
        "plan_container_images",
        "check_images",
    ],
    "prepare": [
        "prepare_run",
        "plan_cut_shift",
        "plan_genome_scope",
        "plan_method_config",
        "plan_peaks_source",
        "plan_tf_scope",
        "collect_results",
        "analyze_footprints",
        "make_browser_tracks",
    ],
    "submit": [
        "submit_job",
        "run_downstream",
        "run_peak_calling",
        "benchmark_caller",
        "find_unannotated_consensus",
        "submit_code",
        "submit_local_script",
        "submit_remote_slurm_job",
    ],
    "status": ["job_health", "monitor_remote_slurm_job", "read_remote_log", "connect_hpc"],
    "data": [
        "list_benchmark_datasets",
        "fetch_benchmark_data",
        "plot_benchmark",
        "ensure_references",
        "install_reference_bundle",
        "sync_drivers",
        "install_remote_apptainer",
    ],
}


def submission_blocked(
    name: str,
    arguments: Mapping[str, Any] | None,
    *,
    allow_submit: bool,
) -> str | None:
    """The agent submit switch is retired. ``dry_run`` stays on the tool."""
    del name, arguments, allow_submit
    return None


def filter_tools(tools: list[dict[str, Any]], allowed: set[str] | None) -> list[dict[str, Any]]:
    if allowed is None:
        return tools
    return [t for t in tools if t.get("name") in allowed]

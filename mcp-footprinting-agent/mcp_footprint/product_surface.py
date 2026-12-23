"""Formal Footprint MCP product surface (≤128 tools).

``PRODUCT_TOOLS`` is the allowlist of tools that may remain registered on the
formal Footprint server. ``enforce_product_surface`` removes anything else and
fails closed when the allowlist and the live registry disagree.

Internal Python helpers (merged-away or maintenance functions) may still exist
on ``mcp_footprint.server`` without MCP registration. See ``MERGED_INTO`` and
``DEV_OR_MAINTENANCE_TOOLS``.

HPC lives in a separate server and is not counted here.
"""

from __future__ import annotations

from typing import Any, Mapping

# Some MCP hosts list at most 128 tools per server. Product target.
PRODUCT_TOOL_LIMIT = 128

# Explicit formal surface. Order is documentation-only; enforcement is by set.
PRODUCT_TOOLS = frozenset({
    "analyze_footprints",
    "assess_external_footprint",
    "benchmark_caller",
    "benchmark_naked",
    "benchmark_scbenchmark",
    "bootstrap_scprinter_offline_cache",
    "build_footprint_consensus",
    "build_peakseq_mapdir",
    "check_external_evaluate_readiness",
    "check_footprint_quality",
    "check_images",
    "check_reference_paths",
    "check_registry",
    "check_run_readiness",
    "collect_results",
    "compare_callers",
    "compare_methods",
    "confirm_evaluate_gt_staging",
    "confirmation_policy",
    "connect_runtime_host",
    "context_resolve",
    "demo_download_health",
    "describe_analysis_stage",
    "describe_caller",
    "ensure_cell_tf_list",
    "ensure_fimo",
    "ensure_hint_rgtdata",
    "ensure_pipeline_global_config",
    "ensure_references",
    "ensure_scprinter_cache",
    "fetch_benchmark_data",
    "find_unannotated_consensus",
    "import_chip_union_beds",
    "import_evaluate_reference_set_cache",
    "inspect_inputs",
    "install_demo_package",
    "install_reference_bundle",
    "install_remote_apptainer",
    "job_health",
    "list_benchmark_datasets",
    "list_callers",
    "list_demo_packages",
    "list_reference_staging",
    "make_browser_tracks",
    "plan_access_bias",
    "plan_annotation_groups",
    "plan_autonomous_workflow",
    "plan_benchmark_preprocess",
    "plan_chip_union_staging",
    "plan_container_images",
    "plan_cut_shift",
    "plan_evaluate_ground_truth",
    "plan_external_evaluate",
    "plan_figure_route",
    "plan_figures",
    "plan_fimo_cache_staging",
    "plan_footprint_consensus_evaluate",
    "plan_genome_scope",
    "plan_gwas_trait_scope",
    "plan_method_config",
    "plan_mpbs_backend",
    "plan_peak_calling",
    "plan_peaks_source",
    "plan_phenotype_table",
    "plan_prep_chain",
    "plan_remediation",
    "plan_request",
    "plan_setup_environment",
    "plan_tf_scope",
    "plan_workdir",
    "plot_accuracy_robustness_scalability",
    "plot_benchmark",
    "plot_data",
    "plot_gwas_enrichment",
    "plot_interval_jaccard",
    "plot_length_ridges",
    "plot_method_overview",
    "prepare_demo",
    "prepare_run",
    "preprocess_health",
    "prompt_data_provenance",
    "prompt_evaluate_metric_choice",
    "prompt_fixed_choice",
    "prompt_input_mode",
    "publish_notebook_report",
    "pull_container_images",
    "read_workspace_snapshot",
    "recommend_caller",
    "record_agent_session",
    "record_dialogue",
    "record_execution_result",
    "register_custom_method",
    "register_runtime_executor",
    "resolve_evaluate_metrics",
    "run_autonomous_workflow",
    "run_bedpe_pseudobulk",
    "run_benchmark_preprocess",
    "run_deaminase_prep",
    "run_downsample",
    "run_downstream",
    "run_finemapping",
    "run_gchromvar",
    "run_gwas",
    "run_gwas_trait_scope",
    "run_ldsc",
    "run_peak_calling",
    "run_peaks_fimo",
    "run_pseudocutsite",
    "run_remediation",
    "run_scatac_pseudobulk",
    "run_setup_environment",
    "runtime_identity",
    "server_config",
    "setup_health",
    "stage_benchmark_chip_unions",
    "stage_benchmark_fimo_cache",
    "stage_benchmark_reference_set",
    "submit_job",
    "summarize_run",
    "sync_bundled_pipeline",
    "sync_drivers",
    "unregister_custom_method",
    "use_execution_host",
    "user_method_status",
    "validate_custom_method",
    "verify_benchmark_download",
    "workflow_health",
})

assert len(PRODUCT_TOOLS) <= PRODUCT_TOOL_LIMIT, (
    f"PRODUCT_TOOLS has {len(PRODUCT_TOOLS)} entries; limit is {PRODUCT_TOOL_LIMIT}"
)

# Development, one-off maintenance, or Clean-only research helpers.
# Kept as Python functions when useful; not MCP-registered on Main.
DEV_OR_MAINTENANCE_TOOLS = frozenset({
    "verify_pipeline_gitlab",
    "dry_run_independent_preparation",
    "generate_dataset_index",
})

# True aliases or near-duplicate agent entry points folded into a canonical tool.
MERGED_INTO: Mapping[str, str] = {
    "prompt_analysis_goal": "prompt_fixed_choice",
    "prompt_assay": "prompt_fixed_choice",
    "prompt_recommendation_preference": "prompt_fixed_choice",
    "prompt_motif_strategy": "prompt_fixed_choice",
    "explain_evaluate_vs_mpbs": "prompt_evaluate_metric_choice",
    "restore_confirmations": "confirmation_policy",
    "waive_confirmations": "confirmation_policy",
    "job_status": "job_health",
    "pull_container_image_keys": "pull_container_images",
    "pull_images_for_caller": "pull_container_images",
    "resolve_container_pull_targets": "plan_container_images",
    "list_images": "plan_container_images",
    "list_figure_panels": "plan_figure_route",
    "list_vuckovic_gwas_traits": "plan_gwas_trait_scope",
    "list_runtime_executors": "use_execution_host",
    "apply_runtime_executor": "connect_runtime_host",
    "repair_reference_paths": "check_reference_paths",
    "plan_apptainer_environment": "plan_setup_environment",
    "plan_docker_environment": "plan_setup_environment",
}

REMOVED_FROM_SURFACE = frozenset(DEV_OR_MAINTENANCE_TOOLS) | frozenset(MERGED_INTO)

# Agent-facing aliases that readiness / remediation hints may still emit.
AGENT_TOOL_ALIASES: Mapping[str, str] = dict(MERGED_INTO)

# Formal product modules that must remain represented on the surface.
PRODUCT_CAPABILITY_MODULES = (
    "caller_recommend",
    "questionnaire_prompts",
    "request_planning",
    "execution_host",
    "assay_preparation",
    "run_submit_collect",
    "benchmark",
    "figure_plotting",
    "reporting",
    "containers",
    "references_staging",
    "gwas_enrichment",
    "autopilot_remediation",
    "resource_health",
    "custom_methods",
    "external_evaluate",
)


def assert_within_limit(registered_names: set[str] | frozenset[str]) -> None:
    n = len(registered_names)
    if n > PRODUCT_TOOL_LIMIT:
        raise AssertionError(
            f"Footprint product surface has {n} tools; limit is {PRODUCT_TOOL_LIMIT}"
        )


def removed_still_registered(registered_names: set[str] | frozenset[str]) -> set[str]:
    return set(registered_names) & set(REMOVED_FROM_SURFACE)


def resolve_agent_tool_name(name: str) -> str | None:
    """Map a hint/alias to a formal MCP tool, or None when unknown."""
    text = str(name or "").strip()
    if not text:
        return None
    if text in PRODUCT_TOOLS:
        return text
    mapped = AGENT_TOOL_ALIASES.get(text)
    if mapped and mapped in PRODUCT_TOOLS:
        return mapped
    return None


def enforce_product_surface(mcp: Any) -> set[str]:
    """Keep only ``PRODUCT_TOOLS`` on ``mcp``. Fail closed on mismatch.

    Removes tools that are not on the allowlist. Raises when the allowlist
    entry is missing after filtering, when names collide, or when the count
    exceeds ``PRODUCT_TOOL_LIMIT``.
    """
    manager = getattr(mcp, "_tool_manager", None)
    if manager is None:
        raise RuntimeError("MCP server has no tool manager")
    tools = list(manager.list_tools())
    names = [tool.name for tool in tools]
    if len(names) != len(set(names)):
        dupes = sorted({n for n in names if names.count(n) > 1})
        raise RuntimeError(f"duplicate MCP tool registration: {', '.join(dupes)}")

    registered = set(names)
    for extra in sorted(registered - PRODUCT_TOOLS):
        try:
            mcp.remove_tool(extra)
        except Exception as exc:  # pragma: no cover - SDK variance
            raise RuntimeError(f"failed to remove non-product tool {extra!r}: {exc}") from exc

    final = {tool.name for tool in manager.list_tools()}
    missing = PRODUCT_TOOLS - final
    if missing:
        raise RuntimeError(
            "product allowlist tools missing from registry: "
            + ", ".join(sorted(missing))
        )
    leaked = final - PRODUCT_TOOLS
    if leaked:
        raise RuntimeError(
            "non-product tools still registered after enforce: "
            + ", ".join(sorted(leaked))
        )
    assert_within_limit(final)
    if final != PRODUCT_TOOLS:
        raise RuntimeError("product surface does not exactly match PRODUCT_TOOLS")
    return final

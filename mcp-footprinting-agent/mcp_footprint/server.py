"""MCP Footprint Agent server.

Exposes tools to (1) choose a footprint caller from benchmark evidence and
(2) run it — and downstream GWAS analyses — on the user's data via containers,
locally or over SSH, under SLURM or detached.

Run:  python -m mcp_footprint          (stdio transport)
"""

from __future__ import annotations

import copy
import json
import re
import shlex
import logging
import math
import time
from pathlib import Path
from typing import Any

import yaml
from mcp.server.mcpserver import MCPServer

from .execution_entry import auxiliary_tool, command_preview, managed_science_tool

from .client_instructions import FOOTPRINT_INSTRUCTIONS
from .protocol_host import attach, serve

from .benchmark import load_benchmark
from .catalog import load_catalog
from .job_health import PROGRESS_FILES, assess_job_health, read_step_progress
from .job_scope import (
    collect_progress_files,
    finalize_spec_payload,
    persist_job_scope,
)
from .motif_species import resolve_fimo_root as _resolve_fimo_root_for_genome
from .setup_orchestrator import (
    build_setup_inventory,
    require_confirmed_plan,
    run_orchestrated_setup,
)
from .setup_progress import SetupProgressWriter, read_setup_progress, setup_summary_path
from .workflow_progress import build_workflow_bars, load_plan_for_workflow, _figure_report_snapshot
from .job_resources import (
    apply_measured_library as _apply_measured_library,
    estimate_runtime,
    library_counts_from_alignment,
)
from .workspace_roots import run_unit_dir
from .figure_render import (
    catalog_summary as _catalog_summary,
    plan_figure_route as _plan_figure_route,
)
from .runtime_guard import install_runtime_guard
from .session_record import (
    install_tool_tracing,
    record_session as _record_agent_session,
    should_collect_run_results,
)
from .request_plan import current_request_plan, draft_request_plan, setup_gate
from .benchmark_data import (
    Resolved, collect_probe_paths, dataset_table, execution_exists_map, resolve_dataset,
)
from .benchmark_download_verify import (
    inspect_dataset_downloads as _inspect_dataset_downloads,
    plan_download_verification as _plan_download_verification,
    _recorded_summary as _recorded_checksums_summary,
)
from .benchmark_auto_prep import (
    build_prep_submission,
    execution_summary,
    mark_step_submitted,
    merge_plan_with_state,
    next_auto_step,
    plan_benchmark_preprocess as _plan_benchmark_preprocess,
    resolve_plan_for_run,
    sync_step_statuses_from_disk,
)
from .benchmark_preprocess_progress import (
    assess_preprocess_health,
    persist_preprocess_artifacts,
)
from .pipeline_git import verify_pipeline_gitlab as _verify_pipeline_gitlab_access
from .pipeline_benchmark_runner import (
    phase_for_evaluate_request,
    pipeline_checkout_block,
    runner_slug_for_caller,
    should_use_pipeline_runner,
    submit_pipeline_benchmark,
)
from .config import ActiveConfig, Config, install_base_config, load_config, write_reference_path
from .confirmation_policy import (
    asks,
    confirmation_satisfied,
    restore as _restore_confirmations,
    view_policy as _view_confirmation_policy,
    waive as _waive_confirmations,
)
from .executor import Executor, is_safe_path, remote_executor_id
from .profiles import (
    PROFILES,
    expand_scbenchmark_samples,
    is_naked_profile,
    is_scbenchmark_profile,
    normalize_profile,
    scbenchmark_replicates,
)
from .recommender import recommend as _recommend
from .registry import caller_requires_peaks, get_caller, normalize_assay
from .runs import (JobSpec, build_caller_spec, build_downstream_spec, build_prep_spec,
                   build_reference_spec, collect_entry_images, container_exec, resolve_image,
                   resolve_bedpe_assay,
                   DOWNSTREAM_STAGES, DOCUMENTED_DOWNSTREAM_STAGES,
                   PREP_STAGES, REFERENCE_STAGES, load_analyses,
                   motif_stage_for_caller, native_label_mode_for_caller,
                   evaluate_filter_defaults_for_caller, plan_container_requirements,
                   SCORED_BED_NAME, ANNOTATIONS_NAME)
from .footprint_consensus import (
    build_consensus_manifest,
    normalize_consensus_runs,
    plan_consensus_evaluate_workflow,
    validate_consensus_parameters,
    validate_consensus_paths,
)
from .evaluate_mpbs import (
    explain_evaluate_vs_mpbs as _explain_evaluate_vs_mpbs,
    prompt_evaluate_metric_choice as _prompt_evaluate_metric_choice,
    resolve_metrics_axis_plan,
)
from .external_inputs import (
    assess_external_footprint as _assess_external_footprint,
    check_external_evaluate_readiness as _check_external_evaluate_readiness,
    plan_external_evaluate_gate as _plan_external_evaluate_gate,
    plan_external_evaluate_workflow as _plan_external_evaluate_workflow,
    probe_footprint_bed_neighbors as _probe_footprint_bed_neighbors,
    prompt_data_provenance as _prompt_data_provenance,
    prompt_input_mode as _prompt_input_mode,
)
from .genome_scope import plan_genome_scope as _plan_genome_scope
from .genome_scope import provided_cross_cell_inputs as _provided_cross_cell_inputs
from .readiness import assess_hint_rgtdata as _assess_hint_rgtdata
from .readiness import assess_scprinter_cache as _assess_scprinter_cache
from .readiness import check_run_readiness as _check_run_readiness
from .shift_plan import PreShiftUnresolved, plan_cut_shift as _plan_cut_shift, normalize_pre_shifted
from .tf_scope import plan_tf_scope as _plan_tf_scope
from .bam_layout_plan import (
    default_bam_layout,
    normalize_bam_layout,
    plan_bam_layout as _plan_bam_layout,
)
from .peak_calling_plan import plan_peak_calling as _plan_peak_calling
from . import paper_figures as _paper_figures
from .access_bias_plan import (
    access_bias_gate_applies,
    plan_access_bias as _plan_access_bias,
)
from .peaks_plan import (
    normalize_peaks_source,
    peaks_gate_applies,
    plan_peaks_source as _plan_peaks_source,
    peaks_path_provided,
    PEAKS_SOURCE_INTERNAL,
)
from .motif_strategy import prompt_motif_strategy as _prompt_motif_strategy
from .choice_prompts import (
    prompt_analysis_goal as _prompt_analysis_goal,
    prompt_assay as _prompt_assay,
    prompt_fixed_choice as _prompt_fixed_choice,
    prompt_recommendation_preference as _prompt_recommendation_preference,
)
from .method_config import (
    confirmed_env,
    resolve_method_config,
    plan_method_config as _plan_method_config,
)
from .prep_chain import infer_input_kind, plan_prep_chain as _plan_prep_chain
from .workdir import (
    plan_workdir as _plan_workdir,
    revoke_workdir_grant,
    touch_workspace_dirs,
    workdir_gate as _workdir_gate,
    workdir_is_confirmed as _workdir_is_confirmed,
    workspace_create_gate,
)
from .workspace_layout import apptainer_shell_prefix, workspace_layout_for_cfg
from .chip_unions import (
    chip_union_plan as _chip_union_plan,
    confirm_chip_union_download as _confirm_chip_union_download,
    import_chip_bed_command,
)
from .fimo_staging import (
    confirm_fimo_cache_download as _confirm_fimo_cache_download,
    fimo_plan as _fimo_plan,
)
from .reference_set import (
    confirm_evaluate_gt_staging as _confirm_evaluate_gt_staging,
    confirm_reference_set_download as _confirm_reference_set_download,
    import_bound_cache_command,
    plan_evaluate_ground_truth as _plan_evaluate_ground_truth,
)
from .user_methods import (
    contract_template as _user_method_contract,
    load_effective_registry as _load_effective_registry,
    primary_user_registry_path as _primary_user_registry_path,
    register_custom_method_config as _register_custom_method_config,
    remove_user_method as _remove_user_method,
    user_method_status as _user_method_status,
    validate_method_entry as _validate_method_entry,
    write_user_method as _write_user_method,
)


def _canon_registry_name(reg: dict[str, Any], name: str) -> str:
    """Registry key for a caller, including historical aliases."""
    from .method_identity import canonical_method_id

    mapped = canonical_method_id(name)
    if mapped and mapped in reg:
        return mapped
    if name in reg:
        return name
    low = str(name).strip().lower()
    for key in reg:
        if key.lower() == low:
            return key
    raise KeyError(f"Unknown caller '{name}'. Known: {', '.join(sorted(reg))}")

# --------------------------------------------------------------------------
# Startup config. Tool calls read a private copy and do not change this one.
# --------------------------------------------------------------------------
install_base_config(load_config())
CFG = ActiveConfig()
logging.basicConfig(level=getattr(logging, CFG.log_level, logging.INFO),
                    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("footprint-mcp")

# Teach method_config about user methods before any tool builds a plan.
_USER_METHOD_CONFIG = _register_custom_method_config(CFG)

mcp = MCPServer(CFG.server_name, instructions=FOOTPRINT_INSTRUCTIONS)
attach(mcp)
install_tool_tracing(mcp)


def _registry() -> dict[str, dict[str, Any]]:
    """Shipped registry plus user overlays (see registry/user_tools.yaml)."""
    return _load_effective_registry(CFG)


def _executor() -> Executor:
    executor = Executor(CFG.execution)
    executor.host_config = CFG
    return executor


def _executor_probe_identity() -> dict[str, str]:
    """Which host the current call's executor will probe (not a persisted session)."""
    execution = CFG.execution
    return {
        "mode": str(getattr(execution, "mode", "") or "").strip() or "local",
        "executor_id": str(getattr(execution, "executor_id", "") or "").strip(),
        "ssh_host": str(getattr(execution, "ssh_host", "") or "").strip(),
        "scheduler": str(getattr(execution, "scheduler", "") or "").strip(),
    }


def _run_dir_missing_payload(run_dir: str) -> dict[str, Any]:
    """Refuse a missing run archive with the probed host named — never imply laptop-local only."""
    ident = _executor_probe_identity()
    return {
        "ok": False,
        "error": (
            "run_dir not found on execution host "
            f"(mode={ident['mode']}, "
            f"executor_id={ident['executor_id'] or '(none)'}, "
            f"ssh_host={ident['ssh_host'] or '(none)'}): {run_dir}"
        ),
        "run_dir": run_dir,
        "probed_execution": ident,
        "next": (
            "Pass the same execution= object used for prepare_run/submit_job "
            "(from use_execution_host / connect_runtime_host). "
            "HPC archives under remote paths are not visible to the default local executor. "
            "Do not copy results onto the laptop to satisfy this probe."
        ),
    }


def _attach_planned_bars(payload: dict[str, Any], plan: dict[str, Any] | None) -> None:
    """Zero-progress bars for the steps this plan will run, before setup starts."""
    if not isinstance(plan, dict):
        return
    from .request_plan import reconcile_step_estimates

    plan = reconcile_step_estimates(plan)
    tools = [str(tool) for tool in (plan.get("setup_tools") or []) if tool]
    if not tools:
        return
    from .setup_progress import build_setup_bars, planned_setup_doc

    doc = planned_setup_doc(tools)
    estimates = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    locked = estimates.get("locked_steps") if isinstance(estimates, dict) else None
    if isinstance(locked, list):
        doc["locked_steps"] = [
            row for row in locked
            if isinstance(row, dict) and row.get("kind") == "setup"
        ]
    from .workflow_progress import present_full_bars

    segment = build_setup_bars(doc)
    payload["bars"] = present_full_bars(plan=plan, setup_doc=doc, setup_bars=segment)


def _resolve_phenotype_request(
    phenotype_table: str | None,
    phenotypes: Any,
) -> tuple[str, list[dict[str, Any]]]:
    """Load a phenotype table from the execution host, not this laptop's disk.

    A directory or a metadata file is normalized to a phenotype table first.
    A file that already matches the table schema is reused.
    """
    from .phenotype_discover import resolve_execution_phenotypes

    return resolve_execution_phenotypes(
        phenotype_table,
        phenotypes,
        mode=CFG.execution.mode,
        container_runtime=CFG.execution.container_runtime,
        binds=list(CFG.execution.binds or []),
        executor=_executor(),
        ssh_host=CFG.execution.ssh_host,
    )


def _phenotype_failure(exc: ValueError, *, q: str | None = "Q21") -> dict[str, Any]:
    from .phenotype_discover import PhenotypeNeedsInput

    payload: dict[str, Any] = {"ok": False, "error": str(exc)}
    if q:
        payload["q"] = q
    if isinstance(exc, PhenotypeNeedsInput):
        payload["needs_input"] = True
        payload["questions"] = list(exc.questions)
        payload["candidates"] = list(exc.candidates)
        payload["missing_fields"] = list(exc.missing_fields)
    return payload


def _exec_exists_map(paths: list[str] | None = None) -> dict[str, bool]:
    """Batch ``test -e`` on the execution host (one SSH round-trip)."""
    ex = _executor()
    probe = getattr(ex, "paths_exist", None)
    if not callable(probe):
        return {}
    return probe(paths or [])


def _runs_root_on_host(path: str) -> bool | None:
    """Whether ``runs_root`` exists. None when the host could not be probed."""
    text = str(path or "").strip()
    if not text:
        return False
    if str(CFG.execution.mode) == "ssh":
        found = _exec_exists_map([text])
        if text not in found:
            return None
        return bool(found[text])
    return Path(text).is_dir()


def _bed_neighbors_for_footprint(bed: str, *, probe: bool) -> dict[str, Any] | None:
    """Neighbor discovery on the execution backend, shared by assess and readiness."""
    if not probe:
        if str(CFG.execution.mode) == "ssh":
            return {"sibling_files": [], "score_summary": None, "listing_error": None}
        return None
    return _probe_footprint_bed_neighbors(_executor(), bed)


def _resolve_dataset(name: str, *, fetch: bool = False,
                     exists: dict[str, bool] | None = None):
    """resolve_dataset with execution-host existence (not the MCP laptop)."""
    executor = _executor() if str(CFG.execution.mode) == "ssh" else None
    if exists is None:
        exists, probe_error = execution_exists_map(
            CFG, _executor(), collect_probe_paths(CFG),
        )
        if probe_error:
            failed = Resolved(name=name, assay="", sample="")
            failed.missing.append(probe_error)
            failed.notes.append(probe_error)
            return failed
    return resolve_dataset(
        CFG, name, fetch=fetch, exists=exists, executor=executor,
    )


def _benchmark():
    """Load benchmark results; try the remote artifact if local is a placeholder."""
    bench = load_benchmark(CFG.benchmark_results)
    if not bench.is_measured and CFG.benchmark_results_remote:
        res = _executor().read_file(CFG.benchmark_results_remote, max_bytes=None)
        if res.ok and res.stdout.strip().startswith("{"):
            try:
                return load_benchmark(CFG.benchmark_results, remote_text=res.stdout)
            except Exception as e:  # noqa: BLE001
                log.warning("Remote benchmark parse failed: %s", e)
    return bench


def _run_dir(out_name: str) -> str:
    """Per-run output directory: ``{runs_root}/runs/units/{out_name}``.

    Must use the shared helper, not ``{runs_root}/{out_name}``. The workdir-only
    layout puts every unit under ``runs/units/``, and ``read_workspace_snapshot``
    / ``save_snapshot`` resolve ``workspace_snapshot.json`` ONLY there — writing
    the run flat at the workspace root produced a snapshot the resume path could
    never find.
    """
    if not is_safe_path(out_name):
        raise ValueError(f"Unsafe run name: {out_name}")
    return run_unit_dir(CFG.runs_root, out_name)


def _bam_layout_confirmation(
    *,
    stage: str,
    bam_layout: str | None,
    confirm_bam_layout: bool,
    source_hint: str | None = None,
) -> dict[str, Any] | None:
    """Return a gate payload when layout is not confirmed; else None."""
    plan = _plan_bam_layout(
        stage=stage,
        bam_layout=bam_layout,
        confirm_bam_layout=confirmation_satisfied("bam_layout", confirm_bam_layout),
        source_hint=source_hint,
    )
    if plan.get("needs_confirmation"):
        return {
            "ok": False,
            "needs_confirmation": True,
            "stage": stage,
            "bam_layout_plan": plan,
            "next": plan.get("next"),
        }
    return None


def _paired_end_flag(bam_layout: str | None, stage: str | None = None) -> str:
    """'1'/'0' for a resolved layout; `stage` decides the fallback.

    The per-stage fallback matters: a bare "paired" default here would contradict
    pseudocutsite, whose validated layout is single-end.
    """
    layout = normalize_bam_layout(bam_layout) or default_bam_layout(stage)
    return "1" if layout == "paired" else "0"


def _probe_peaks_assessment(peaks: str | None) -> dict[str, Any] | None:
    """Probe the execution host for a supplied peaks path (exists / non-empty / sample).

    A host that cannot answer existence is not the same as a missing file.
    Local mode then reads the path on this machine. An explicit missing answer
    stays a refusal. An empty content sample does not invent a format error
    when the host already said the file is non-empty.
    """
    from .peaks_plan import assess_peaks_file

    if not peaks_path_provided(peaks):
        return None
    path = str(peaks).strip()
    try:
        ex = _executor()
    except Exception:
        return assess_peaks_file(path, local_probe=True)
    exists: bool | None = None
    if callable(getattr(ex, "paths_exist", None)):
        exists_map = _exec_exists_map([path])
        if path in exists_map:
            exists = bool(exists_map[path])
    elif callable(getattr(ex, "probe_paths", None)):
        raw = ex.probe_paths([path])
        item = raw.get(path) if isinstance(raw, dict) else None
        state = getattr(item, "state", item)
        if state in {"present", "file"}:
            exists = True
        elif state in {"missing", "absent"}:
            exists = False
    if exists is None and str(CFG.execution.mode) != "ssh":
        return assess_peaks_file(path, local_probe=True)
    if exists is None:
        return {
            "ok": False,
            "error": f"peaks path could not be probed on the execution host: {path}",
            "code": "peaks_unprobed",
            "peaks": path,
        }
    nonempty = _file_nonempty(ex, path) if exists else False
    sample_text = None
    if exists and nonempty:
        probed = ex.run(f"head -c 65536 {shlex.quote(path)}")
        if probed.ok and (probed.stdout or "").strip():
            sample_text = probed.stdout
    return assess_peaks_file(
        path,
        exists=exists,
        nonempty=nonempty,
        sample_text=sample_text,
        local_probe=False,
    )


def _peaks_source_gate(
    *,
    stage: str,
    caller: str | None,
    peaks: str | None,
    peaks_source: str | None,
    confirm_peaks_source: bool,
    skip_peaks_check: bool,
    caller_info: dict[str, Any],
    bam: str | None = None,
    assay: str | None = None,
    out_name: str | None = None,
    macs_peaks_out_name: str | None = None,
    genome: str | None = None,
    genome_size: str | None = None,
) -> dict[str, Any] | None:
    if not asks("peaks") or not peaks_gate_applies(
        caller_info, caller=caller, assay=assay,
    ):
        return None
    assessment = None
    if peaks_path_provided(peaks) and not skip_peaks_check:
        assessment = _probe_peaks_assessment(peaks)
    plan = _plan_peaks_source(
        stage=stage,
        caller=caller,
        peaks=peaks,
        peaks_source=peaks_source,
        confirm_peaks_source=confirm_peaks_source,
        bam=bam,
        assay=assay,
        out_name=out_name,
        macs_peaks_out_name=macs_peaks_out_name,
        genome=genome,
        genome_size=genome_size,
        peaks_assessment=assessment,
    )
    if plan.get("needs_confirmation") or plan.get("needs_peaks_prep"):
        payload: dict[str, Any] = {
            "ok": False,
            "needs_confirmation": bool(plan.get("needs_confirmation")),
            "peaks_plan": plan,
            "next": plan.get("next"),
        }
        if plan.get("needs_peaks_prep"):
            payload["needs_peaks_prep"] = True
            payload["error"] = plan.get("error") or (
                "peaks missing — run MACS2 or supply peaks path"
            )
            if plan.get("genome_size"):
                payload["genome"] = plan.get("genome")
                payload["genome_size"] = plan.get("genome_size")
        elif plan.get("error"):
            payload["error"] = plan["error"]
        else:
            payload["error"] = "peaks source not confirmed"
        if plan.get("suggested_peak_calling"):
            payload["suggested_peak_calling"] = plan["suggested_peak_calling"]
        if plan.get("peaks_assessment"):
            payload["peaks_assessment"] = plan["peaks_assessment"]
        return payload
    if plan.get("confirmed") and peaks_path_provided(peaks) and genome:
        from .chromosome_gate import check_local_inputs, execution_block
        from .genome_refs import explicit_genome_build, resolve_genome_build

        if explicit_genome_build(str(genome)) is None:
            return None
        _build, fasta, sizes = resolve_genome_build(CFG, str(genome))
        chrom_report = check_local_inputs(
            genome=str(genome),
            genome_confirmation="confirmed",
            bam=bam,
            peaks=peaks,
            peaks_origin="user",
            fasta=fasta,
            chrom_sizes=sizes,
            caller=caller,
            caller_profile=caller_info.get("chromosome_profile") if isinstance(caller_info, dict) else None,
            require_reference=True,
        )
        blocked = execution_block(chrom_report)
        if blocked:
            blocked["peaks_plan"] = plan
            blocked["chromosome_compatibility"] = chrom_report
            return blocked
    return None


def _download_complete_gate(
    *,
    dataset: str,
    confirm_download_complete: bool,
    stage: str,
    record_checksums: bool = False,
) -> dict[str, Any] | None:
    if not asks("download_complete"):
        return None
    exists_map = _exec_exists_map(collect_probe_paths(CFG))
    plan = _plan_download_verification(
        CFG,
        dataset,
        exists=exists_map,
        executor=_executor(),
        confirm_download_complete=confirm_download_complete,
        record_checksums=record_checksums,
    )
    if plan.get("ok"):
        return None
    payload: dict[str, Any] = {
        "ok": False,
        "stage": stage,
        "dataset": dataset,
        "download_verification": plan.get("download_verification"),
        "needs_confirmation": bool(plan.get("needs_confirmation")),
        "next": plan.get("next"),
    }
    if plan.get("error"):
        payload["error"] = plan["error"]
    elif plan.get("needs_confirmation"):
        payload["error"] = "download integrity not confirmed by user"
    else:
        payload["error"] = "download failed integrity checks"
    return payload


def _access_bias_gate(
    *,
    stage: str,
    caller: str | None,
    naked_bam: str | None,
    bias_source: str | None,
    confirm_bias_strategy: bool,
) -> dict[str, Any] | None:
    if not access_bias_gate_applies(caller=caller):
        return None
    plan = _plan_access_bias(
        stage=stage,
        caller=caller,
        naked_bam=naked_bam,
        bias_source=bias_source,
        confirm_bias_strategy=confirm_bias_strategy,
    )
    if plan.get("needs_confirmation") or plan.get("error"):
        return {
            "ok": False,
            "needs_confirmation": bool(plan.get("needs_confirmation")),
            "bias_plan": plan,
            "next": plan.get("next"),
            "error": plan.get("error") or "ACCESS bias strategy not confirmed",
        }
    return plan


from .workflow_sequence import (
    memory_bytes as _memory_bytes,
    sequential_workflow as _sequential_workflow,
    slurm_seconds as _slurm_seconds,
    slurm_time as _slurm_time,
)


# --------------------------------------------------------------------------
# Advisory tools
# --------------------------------------------------------------------------
@mcp.tool()
def list_callers(assay: str | None = None, compute: str | None = None,
                 include_user: bool = True) -> dict[str, Any]:
    """List footprint callers in the registry, optionally filtered by assay/compute.

    This is a catalog. It does not rank callers and it does not choose one.
    If ``recommend_caller`` already returned ``recommendation_status``, do not
    call this tool to resolve that result.
    The method name shown to the user is ``display_name``. ``HINT`` is the
    registry id for RGT-HINT. Name that method RGT-HINT in replies.

    Args:
        assay: e.g. "ATAC-seq", "DNase-seq", "scATAC-seq", "deaminase-based assay" (aliases accepted).
        compute: "cpu" or "gpu" to filter.
        include_user: include user-provided methods (registry/user_tools.yaml).
            Set False to list only the shipped benchmark set.
    """
    from .method_identity import display_name as _method_display_name
    from .registry import caller_supports
    reg = _registry()
    out = []
    for name, info in reg.items():
        if info.get("origin") == "user" and not include_user:
            continue
        if not caller_supports(info, assay=assay, task="footprinting",
                               compute=(None if compute in (None, "any") else compute)):
            continue
        out.append({
            "caller": name,
            "display_name": info.get("display_name") or _method_display_name(name),
            "assays": info.get("assays"), "strategy": info.get("strategy"),
            "compute": info.get("compute"), "maturity": info.get("maturity"),
            "origin": info.get("origin", "shipped"),
            "in_ranking": info.get("in_ranking", False), "notes": info.get("notes"),
        })
    return {"count": len(out), "callers": out}


@mcp.tool()
def describe_caller(caller: str) -> dict[str, Any]:
    """Return the full registry entry for one caller (inputs, container, caveats).

    Historical names resolve to the registry id. ``display_name`` is the
    label shown to the user. Image and executable names are unchanged.
    """
    from .method_identity import aliases_for, display_name as _method_display_name

    reg = _registry()
    name = _canon_registry_name(reg, caller)
    info = get_caller(reg, name)
    return {
        "caller": name,
        **info,
        "display_name": info.get("display_name") or _method_display_name(name),
        "aliases": aliases_for(name),
    }


def explain_evaluate_vs_mpbs() -> dict[str, Any]:
    """Contrast primary footprint evaluate with secondary peak MPBS.

    Primary: footprint intervals → ``evaluate/metrics.json``.
    Secondary: FIMO sites inside peaks, labeled by ChIP and scored from the footprint BED.
    When that metrics.json is missing, ``run_downstream(stage='mpbs_peak')`` builds it.
    """
    return _explain_evaluate_vs_mpbs()


@mcp.tool()
def prompt_evaluate_metric_choice(runtime: str = "slurm") -> dict[str, Any]:
    """Ask the user which evaluate metric they need before enabling evaluate or submitting.

    **Always call this** (or ask the same question in chat) when the user wants evaluate:
    footprint AUPRC only, peak MPBS only, or both. MCP containers run footprint AUPRC only;
    peak MPBS is a separate stage (see ``why_not_mcp_container`` in the response).

    The response includes ``evaluate_vs_mpbs`` (primary footprint evaluate vs secondary
    peak MPBS). That explanation was previously a separate ``explain_evaluate_vs_mpbs`` tool.

    Args:
        runtime: ``slurm`` for cluster batch jobs, ``mcp`` for one-shot composite jobs.
    """
    out = _prompt_evaluate_metric_choice(runtime=runtime)
    if isinstance(out, dict):
        out = {**out, "evaluate_vs_mpbs": explain_evaluate_vs_mpbs()}
    return out


@mcp.tool()
def resolve_evaluate_metrics(metrics_axis: str) -> dict[str, Any]:
    """Translate ``evaluate.metrics_axis`` (from user choice) into HPC toggles and MCP limits.

    ``metrics_axis``: ``footprint_auprc`` | ``mpbs_peak`` | ``both``.
    """
    return resolve_metrics_axis_plan(metrics_axis)


@mcp.tool()
def prompt_input_mode() -> dict[str, Any]:
    """Ask whether to run a registry caller or only evaluate user-supplied footprint BED/track.

    Call this early while filling the Q table. When the user chooses ``evaluate_external_only``, do not use
    ``prepare_run`` / caller ``submit_job``; use ``assess_external_footprint`` and
    ``plan_external_evaluate`` → ``run_downstream`` (motif → evaluate → optional mpbs_peak).
    """
    return _prompt_input_mode()


@mcp.tool()
def prompt_data_provenance() -> dict[str, Any]:
    """Ask where raw inputs (BAM/peaks/fragments) come from — per-sample user paths or public fetch."""
    return _prompt_data_provenance()


@mcp.tool()
def list_demo_packages() -> dict[str, Any]:
    """List the shipped demo packages and the questionnaire answers that demo already fixes.

    ``plan_request(scenario=...)`` is the entry for a demo and for every
    other request. That call reads this configuration and the package
    status. Do not call this tool before the plan. ``configuration`` is the
    demo: input mode, data source, assay, genome, analysis goal, and the
    recommendation preference are already chosen. Do not call the prompt
    tools to ask those again. If the user did not name a scenario, ask only
    which of bulk, scatac, or bmmc, and which method category
    (motif-agnostic or motif-informed). The plan then names ``recommend_caller``.
    Call that with ``plan.demo.recommend_caller``, then ``plan_request`` again
    with the same scenario and the suggested caller. This list does not install
    packages and does not mean preparation is finished. Missing packages are
    downloaded first with ``prepare_demo`` or ``install_demo_package`` and
    ``confirm_download=True``. That download does not confirm the plan. A full
    install without that flag waits for ``plan_request(confirm=True)``. ``scatac`` defaults are
    library mode plus ``barcodes.txt``; that package has no cell-type table.
    ``bmmc`` defaults are by-celltype plus ``barcode_map.tsv``,
    ``cell_class.tsv``, and Ery, Mono, HSC. Pass those paths to
    ``run_scatac_pseudobulk``.
    """
    from .demo_packages import DemoPackageError, demo_configuration, package_status
    from .execution_session import restore_execution_session

    restore_execution_session(CFG)
    try:
        status = package_status()
        status["configuration"] = demo_configuration(status=status)
    except DemoPackageError as exc:
        return {"ok": False, "error": str(exc)}
    return status


@mcp.tool()
@auxiliary_tool("setup")
def install_demo_package(
    package: str,
    force: bool = False,
    confirm_download: bool = False,
) -> dict[str, Any]:
    """Install one shipped demo package: mini_reference, bulk, scatac, bmmc, or fimo_chr19.

    Prefer ``prepare_demo`` when the user named a scenario. A package that is
    already unpacked is reused. A full run refuses until
    ``plan_request(confirm=True)`` lists that package. ``confirm_download=True``
    fetches this package before that sign-off when it is not on disk yet.
    """
    from .request_plan import demo_switch_block

    blocked = demo_switch_block(package=package, confirm_download=confirm_download)
    if blocked:
        return blocked
    from .demo_packages import install_demo_package as _install_demo_package

    return _install_demo_package(package, force=force)


@mcp.tool()
@auxiliary_tool("setup")
def prepare_demo(
    scenario: str,
    force: bool = False,
    confirm_download: bool = False,
) -> dict[str, Any]:
    """Install the fixed package set for one demo scenario.

    ``scenario`` is bulk, scatac, bmmc, or singlecell. ``list_demo_packages``
    only reports status and does not install. A full run refuses until
    ``plan_request(scenario=..., confirm=True)`` names that scenario.
    ``confirm_download=True`` is the earlier step when those packages are not
    on disk yet: it downloads them so caller judgment and time estimates can
    use the files, and it does not confirm the rest of the plan. When the
    plan confirmation was made on a ``context_handle``, pass the same handle.
    The saved plan is used and does not need to be echoed. A package that is
    already unpacked is reused and is not downloaded again. This does not
    choose a caller and does not submit a job. Listing packages is not preparation.
    """
    from .execution_session import restore_execution_session
    from .request_plan import demo_switch_block

    restore_execution_session(CFG)
    from .execution_session import persist_active_execution

    persist_active_execution(CFG)
    blocked = demo_switch_block(scenario=scenario, confirm_download=confirm_download)
    if blocked:
        return blocked
    from .demo_packages import prepare_demo as _prepare_demo

    result = _prepare_demo(scenario, force=force)
    if confirm_download and result.get("ok"):
        result["input_download_only"] = True
        result["next"] = (
            "The demo inputs are downloading or already unpacked. "
            "Use those files for caller judgment and time estimates, then list "
            "the remaining confirmation items in one plan. One agreement covers "
            "that plan. Do not start the caller from this download."
        )
    return result


@mcp.tool()
def demo_download_health(scenario: str = "") -> dict[str, Any]:
    """Byte progress of a demo download already running on the execution host.

    Reads ``{runs_root}/_demo_cache``: partial bytes, pid, command, exit file,
    and whether the unpack directory exists. Does not start a download.
    ``scenario`` is bulk, scatac, bmmc, or singlecell. An empty value uses the
    scenario recorded by ``prepare_demo``. ``summary`` is the English report.
    Rewrite it in the user's language and keep every section: the current-step
    bar with sizes, elapsed time, rate, and remaining time; the process sentence
    with pid, command, partial path, exit code, error, and unpack directory;
    the Overall progress bar, which moves with that step instead of staying at 0 until
    the step finishes; the package table; and the plan order as text, with no
    progress bar. While ``in_progress`` is true, do not call ``prepare_demo`` again.
    """
    from .execution_session import restore_execution_session

    restore_execution_session(CFG)
    from .demo_packages import demo_download_health as _demo_download_health

    return _demo_download_health(scenario)


def prompt_motif_strategy() -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``prompt_fixed_choice('motif_strategy')``."""
    return _prompt_motif_strategy()


@mcp.tool()
def prompt_fixed_choice(slot: str) -> dict[str, Any]:
    """Fixed options, an explanation, and a judgment for one questionnaire choice.

    Show ``question_en`` and every option's ``label_en``, ``explanation_zh``, and
    ``judgment_zh``. The stored text is English. Do not drop the judgment and do not pre-select an option.

    ``slot``: ``Q1`` / ``analysis_goal``, ``Q2`` / ``assay``, ``Q3`` / ``motif_metric``,
    ``Q5b`` / ``scatac_aggregation``, ``Q7`` / ``runtime``, ``Q9`` / ``recommendation_preference``,
    ``Q10`` / ``evaluate``, or ``motif_strategy`` / ``method_type``.

    Prefer this tool over the former dedicated ``prompt_analysis_goal``,
    ``prompt_assay``, ``prompt_recommendation_preference``, and
    ``prompt_motif_strategy`` entry points (same payloads via those slots).
    """
    return _prompt_fixed_choice(slot)


def prompt_analysis_goal() -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``prompt_fixed_choice('Q1')``."""
    return _prompt_analysis_goal()


def prompt_assay() -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``prompt_fixed_choice('Q2')``."""
    return _prompt_assay()


def prompt_recommendation_preference() -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``prompt_fixed_choice('Q9')``."""
    return _prompt_recommendation_preference()


@mcp.tool()
def plan_request(
    input_mode: str | None = None,
    data_source: str | None = None,
    assay: str | None = None,
    goal: str | None = None,
    caller: str | None = None,
    genome: str | None = None,
    input_profile: dict | None = None,
    metrics_axis: str | None = None,
    confirm: bool = False,
    bam: str | None = None,
    cram: str | None = None,
    peaks: str | None = None,
    fragments: str | None = None,
    barcodes: str | None = None,
    aggregation_mode: str | None = None,
    phenotype_table: str | None = None,
    sumstats: str | None = None,
    chip_bed: str | None = None,
    footprint_bed: str | None = None,
    fastq_r1: str | None = None,
    calling_track: str | None = None,
    chroms: str | None = None,
    region: str | None = None,
    n_tfs: float | None = None,
    max_motifs: int | None = None,
    n_libraries: float | None = None,
    cell_line: str | None = None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    n_cut_sites: float | None = None,
    scenario: str | None = None,
    strategy: str | None = None,
    max_wall_hours: float | None = None,
    max_mem_gb: float | None = None,
) -> dict[str, Any]:
    """Record the path before any environment setup or download.

    This is the entry for a demo and for every other request. A demo passes
    ``scenario`` and nothing else is required for the first call: the plan
    reads that scenario's published configuration and package status into
    ``plan.demo``. ``strategy`` is motif-agnostic or motif-informed. It does
    not choose the caller and does not measure image downloads. Call the next
    tool named there, usually ``recommend_caller``, then call ``plan_request``
    again with the same scenario and the caller the user named. That call
    measures one short pull per image that caller will download and puts a
    route, a speed, and a time on each image row. The probe tries ``docker.io``,
    then each configured mirror. It waits at most thirty seconds for the pull
    to start and samples until about 1 MiB arrives or fifteen seconds pass, inside
    the 50 second probe timeout, so this call returns. A sample under 1 MiB
    still has a time: the speed from another image on that same route that
    reached 1 MiB, or this image's own short sample. A pull that started but
    transferred no bytes uses the planned transfer rate. An image has no
    estimate only when every route failed to start, and the row names those
    routes. Do not start ``apptainer pull`` and do not write a probe script.
    The full image pull runs in ``run_setup_environment`` after ``confirm=True``.
    Read ``footprint://guide/image-pull-timing`` before this call when that
    index route matches.
    Do not call ``list_demo_packages`` before this. For a request that is not
    a demo, call this only after the user has answered input mode, where the data
    comes from, assay, genome, goal, and (for a new calling run) the caller.
    Give the user the sign-off total, the per-step estimates, and the bars in the user's language. ``estimate_table``, ``step_estimates.text``, and ``bars.text`` are the English log of those numbers.
    The estimate is per step, from previous runs of this method, scaled to
    the work already known: chromosome range (``chroms`` or ``region``),
    library count, and counted library size, plus the scheduler (Slurm or a
    direct run) and Apptainer versus Docker. TF count (``n_tfs`` or
    ``max_motifs``) scales motif and a motif-informed caller. A motif-agnostic
    caller does not change with TF count. A selected demo fills only the
    fields left empty. A user ``n_reads``, ``n_barcodes``, or ``n_cut_sites``
    is the resource-model scale and is not replaced by a demo count or by
    idxstats alignments. Pass ``scenario`` (bulk, scatac, bmmc, or singlecell)
    to read that demo into the plan. This records the workload and the
    package status. It does not download. ``prepare_demo`` runs only after
    ``confirm=True``.
    Naming the caller does not confirm the run. Call this with ``confirm``
    omitted or false. Show ``what_this_run_is.markdown_table`` every time,
    demo or not, before the user decides. Its title is What this run
    is. Keep every row.     Then show ``downloads_and_prep.markdown_table``, the plan, the step
    schedule, the estimate table, and the method and scope fields.
    Environment setup and preprocessing are two different major steps. A step
    that is already finished or will be skipped is not listed. That showing
    is a complete plan only when it also includes the Q question table and the
    E question table, demo or not. Table A is every Q1–Q21 parameter row,
    including a row that was not asked and the reason. Table B is every E row,
    or an empty table. A published demo configuration fills those rows and does
    not omit either table. Then stop. The user decides whether to confirm
    execution or to change the plan. A change is not confirmation: show the
    complete plan again, including both tables. Pass ``confirm=True`` only
    after the user confirms that complete plan.
    Until then, environment setup and downloads refuse. After confirmation,
    only the tools named in ``setup_steps`` are allowed. The returned ``plan``
    is not stored. Pass it as ``request_plan`` on later calls in this
    conversation. A call that omits ``request_plan`` does not see an earlier plan.
    """
    out = draft_request_plan(
        input_mode=input_mode,
        data_source=data_source,
        assay=assay,
        goal=goal,
        caller=caller,
        genome=genome,
        input_profile=input_profile,
        metrics_axis=metrics_axis,
        confirm=confirm,
        known_callers=set(_registry()) if caller else None,
        bam=bam,
        cram=cram,
        peaks=peaks,
        fragments=fragments,
        barcodes=barcodes,
        aggregation_mode=aggregation_mode,
        phenotype_table=phenotype_table,
        sumstats=sumstats,
        chip_bed=chip_bed,
        footprint_bed=footprint_bed,
        fastq_r1=fastq_r1,
        calling_track=calling_track,
        chroms=chroms,
        region=region,
        n_tfs=n_tfs,
        max_motifs=max_motifs,
        n_libraries=n_libraries,
        cell_line=cell_line,
        n_reads=n_reads,
        n_fragments=n_fragments,
        n_barcodes=n_barcodes,
        n_cut_sites=n_cut_sites,
        scenario=scenario,
        strategy=strategy,
        max_wall_hours=max_wall_hours,
        max_mem_gb=max_mem_gb,
    )
    _attach_planned_bars(out, out.get("plan") if isinstance(out.get("plan"), dict) else None)
    return out


@mcp.tool()
def plan_phenotype_table(
    phenotype_table: str | None = None,
    phenotypes: Any = None,
    confirm_phenotype_table: bool = False,
) -> dict[str, Any]:
    """Q21: show which phenotypes will be tested, and where their data is.

    The phenotype table is either a TSV/CSV (``phenotype_table``) or the
    phenotypes named in the conversation (``phenotypes``): ``"ad, bd, sleep"``,
    ``"ad, bd, and sleep"``, or a list of names or records. Naming them is enough
    to fill the table. ``sumstats``, ``gwas_n``, and ``pip_bed`` can be in
    those records when the user also stated the data. The first call does not
    confirm. After the user agrees in this turn, call again with
    ``confirm_phenotype_table=True``. GWAS goals stay blocked until that
    confirmation is stored on the request plan.
    """
    from .confirmation_policy import confirmation_satisfied

    try:
        label, records = _resolve_phenotype_request(phenotype_table, phenotypes)
    except ValueError as exc:
        return _phenotype_failure(exc)
    agreed = confirmation_satisfied("phenotype_table", confirm_phenotype_table)
    from .request_plan import stamp_user_inputs

    stamp_user_inputs(
        phenotype_table=label,
        phenotype_data=records,
        phenotype_table_confirmed=agreed,
        sources={"phenotype_table": "user_confirmed" if agreed else "user_provided"},
    )
    payload: dict[str, Any] = {
        "ok": True,
        "q": "Q21",
        "topic": "Phenotype table and phenotype data",
        "phenotype_table": label,
        "phenotype_data": records,
        "confirmed": agreed,
        "needs_confirmation": not agreed,
    }
    if not agreed:
        payload["next"] = (
            "Show the user the phenotypes named in the conversation, or the phenotype-table path, and any phenotype data paths already given. "
            "After they agree, call again with the same arguments and confirm_phenotype_table=True. "
            "If the plan is already confirmed, the path is written to user_inputs; otherwise pass phenotype_table to plan_request."
        )
    else:
        payload["next"] = "Q21 is confirmed. Pass phenotype_table to plan_request, or continue the confirmed plan."
    return payload


@mcp.tool()
def plan_annotation_groups(
    ann_table: str,
    group_column: str | None = None,
    confirm_annotation_group: bool = False,
    decline_annotation_group: bool = False,
    derived_ann_table: str | None = None,
) -> dict[str, Any]:
    """E question: ask whether to group footprints by a column other than cell type.

    Reads the annotation table. Cell type stays the default grouping. Every
    other column that is not a row key is listed, with its number of values.
    The user chooses one column or declines. The first call only shows the
    columns. After the user agrees in this turn, pass
    ``confirm_annotation_group=True`` and ``group_column``.

    Confirmation writes a derived ``sample, barcode, celltype`` table whose
    label is the chosen column, plus a ``barcode, cell_type`` map. Pass the
    derived table to ``run_bedpe_pseudobulk`` (or the map to
    ``run_scatac_pseudobulk``). ``summarize_run`` on that footprint directory
    is the comparison. ``run_ldsc`` / ``run_gchromvar`` on the same directory
    is the enrichment. ``decline_annotation_group=True`` keeps cell type only.
    """
    from .annotation_groups import (
        inspect_annotation_groups,
        next_extra_id,
        upsert_extra,
        write_group_annotation,
    )
    from .confirmation_policy import confirmation_satisfied
    from .request_plan import current_request_plan, stamp_user_inputs

    try:
        found = inspect_annotation_groups(ann_table)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    stored = (current_request_plan() or {}).get("user_inputs") or {}
    table_b = list(stored.get("table_b") or []) if isinstance(stored, dict) else []
    chosen = (group_column or "").strip()
    row_keys = set(found.get("row_keys") or [])
    choosable = {row["column"] for row in found["extra_groups"]}
    if found.get("default_group"):
        choosable.add(found["default_group"])
    if chosen and chosen in row_keys:
        return {
            "ok": False,
            "error": f"{chosen} identifies each row. Choose another column, or decline to keep cell type.",
            "extra_groups": found["extra_groups"],
            "row_keys": found.get("row_keys") or [],
        }
    if chosen and chosen not in choosable:
        return {
            "ok": False,
            "error": f"annotation table has no column {chosen}",
            "extra_groups": found["extra_groups"],
        }
    if not chosen and not found["extra_groups"]:
        return {
            "ok": True,
            "asked": False,
            "reason": "annotation has no column besides cell type and row keys",
            "default_group": found["default_group"],
            "row_keys": found.get("row_keys") or [],
            "table_b": table_b,
        }
    agreed = confirmation_satisfied(
        "annotation_group", confirm_annotation_group or decline_annotation_group)
    eid = next_extra_id([row for row in table_b if row.get("topic") != "Annotation grouping"])
    if agreed and decline_annotation_group:
        value = "declined — cell type only"
    elif agreed and chosen:
        value = f"{chosen}; compare groups and run enrichment"
    elif chosen:
        value = f"proposed {chosen}"
    else:
        value = "pending"
    row = {
        "e": eid,
        "topic": "Annotation grouping",
        "asks": (
            "Use an annotation other than cell type (for example brain region) "
            "to call footprints, then compare those groups and run enrichment"
        ),
        "value": value,
        "resolution": "plan_annotation_groups",
    }
    updated = upsert_extra(table_b, row)
    fields: dict[str, Any] = {
        "table_b": updated,
        "annotation_table": found["ann_table"],
        "annotation_extra_groups": [item["column"] for item in found["extra_groups"]],
        "annotation_group_confirmed": bool(agreed and (chosen or decline_annotation_group)),
        "annotation_group_declined": bool(agreed and decline_annotation_group),
    }
    derived: dict[str, str] = {}
    if agreed and chosen and not decline_annotation_group:
        dest = derived_ann_table or str(
            Path(found["ann_table"]).with_name(f"{Path(found['ann_table']).stem}.by_{chosen}.tsv"))
        try:
            derived = write_group_annotation(found["ann_table"], chosen, dest)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "extra_groups": found["extra_groups"]}
        fields["annotation_group_column"] = chosen
        fields["derived_ann_table"] = derived["ann_table"]
        fields["derived_barcode_map"] = derived["barcode_map"]
    stamp_user_inputs(**fields)
    payload: dict[str, Any] = {
        "ok": True,
        "asked": True,
        "table_b": updated,
        "default_group": found["default_group"],
        "extra_groups": found["extra_groups"],
        "row_keys": found.get("row_keys") or [],
        "confirmed": fields["annotation_group_confirmed"],
        "needs_confirmation": not fields["annotation_group_confirmed"],
        "derived": derived,
        "compare": "summarize_run(footprint_dir=the grouped footprint BEDs)",
        "enrichment": "run_ldsc and run_gchromvar on that same footprint_dir",
    }
    if not payload["confirmed"]:
        listed = ", ".join(
            f"{row['column']} ({row['n_levels']} values)" for row in found["extra_groups"]
        )
        payload["next"] = (
            "This is an E-class question. Cell type stays the default group. "
            f"Other columns: {listed}. "
            "The user decides whether to group by one of these columns. "
            "After the user names a column, call plan_annotation_groups(..., group_column=that column, "
            "confirm_annotation_group=True). To keep cell type only, set decline_annotation_group=True."
        )
    elif decline_annotation_group:
        payload["next"] = "Compute footprints by cell type only."
    else:
        payload["next"] = (
            "Run run_bedpe_pseudobulk with derived.ann_table, or run_scatac_pseudobulk with derived.barcode_map. "
            "After footprints exist, summarize_run compares groups and run_ldsc / run_gchromvar enrich that grouping."
        )
    return payload


@mcp.tool()
def record_agent_session(
    confirm: bool = False,
    status: str = "complete",
    run_dir: str | None = None,
    job_id: str | None = None,
    table_b: list[dict[str, str]] | None = None,
    notes: str | None = None,
    merge_agent_session: bool = True,
    also_write_run_dir: bool = True,
) -> dict[str, Any]:
    """Return this call's record. A shared session file is not written.

    The response has **table_a** and **table_b**. Show both. Table A is canonical
    ``Q1``–``Q21`` in ledger order, including slots that were not asked. Table B
    is this session's extra questions, numbered ``E1``, ``E2`` in the order
    asked. Do not renumber Q slots, and do not copy E numbers from an example.
    Pass ``request_plan`` for the plan to include. When ``run_dir`` is set, the
    same JSON is written only to ``<run_dir>/mcp_session_record.json`` on the
    execution host.

    Pass ``confirm=True`` only after the user agrees in **this** turn, or pass
    ``record`` in ``waived_gates`` on this call.
    """
    results: dict[str, Any] | None = None
    rd = (run_dir or "").strip().rstrip("/")
    if rd and is_safe_path(rd) and should_collect_run_results():
        collected = collect_results(rd)
        if isinstance(collected, dict):
            results = collected
    return _record_agent_session(
        CFG,
        confirm=confirm,
        status=status,
        run_dir=run_dir,
        job_id=job_id,
        table_b=table_b,
        results=results,
        notes=notes,
        merge_agent_session=merge_agent_session,
        also_write_run_dir=also_write_run_dir,
    )


@mcp.tool()
def record_dialogue(
    assistant_text: str,
    user_text: str,
    slot: str | None = None,
    selected_id: str | None = None,
    options: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Store one user reply and the assistant text just shown on this task.

    Call this after each user reply, before the next question or the next tool
    that uses that reply. ``assistant_text`` is the text just shown.
    ``user_text`` is the reply. Do not paraphrase either one. For a fixed-choice
    slot pass ``slot`` and ``selected_id``. The stored options are that slot's
    full list. For any other choice, pass the options that were shown and
    ``selected_id``. Pass ``context_handle``. This call does not read the host
    chat. A reply that is not passed here is not stored.
    """
    from .task_archive import record_dialogue_turn

    return record_dialogue_turn(
        assistant_text=assistant_text,
        user_text=user_text,
        slot=slot,
        selected_id=selected_id,
        options=options,
    )


@mcp.tool()
def context_resolve(
    action: str = "open",
    context_handle: str | None = None,
    client_conversation_id: str | None = None,
    client_type: str | None = None,
    task_id: str | None = None,
    task_name: str | None = None,
    objective: str | None = None,
    task_type: str | None = None,
    client_request_id: str | None = None,
    scientific_configuration: dict[str, Any] | None = None,
    records_limit: int | None = None,
    records_offset: int | None = None,
    config_version: str | None = None,
) -> dict[str, Any]:
    """Open or manage the MCP context handle and its tasks for this client.

    The handle is minted by this server. It is not a ChatGPT conversation id.
    At the start of a session call ``action='new_task'``. Pass the returned
    ``context_handle`` on every later footprint tool call in that session.
    Do not reuse another session's handle, and do not treat
    ``_autopilot/confirmed_request_plan.json`` as another task's history.
    This server does not store the handle for the next client turn. Omit it and this server keeps
    the previous per-call behavior. ``list`` shows tasks in this repository
    and does not select one. ``records`` reads one explicit ``task_id`` and
    does not select it, resume it, or submit work. Pass ``config_version``
    with ``records`` to load one historical scientific configuration snapshot.
    Omit ``records_limit`` to return every index row. A positive ``records_limit``
    pages from ``records_offset`` and is not capped.
    ``resume`` and ``switch`` require that handle plus an explicit ``task_id``.
    They do not submit or restart a job. ``update`` (alias
    ``configuration_changed``) writes a new immutable ``config_version`` on the
    named existing task without creating a task or changing ``task_id``.
    """
    from .context_manager import default_manager

    result = default_manager().resolve_action(
        action,
        context_handle=context_handle,
        client_conversation_id=client_conversation_id,
        client_type=client_type,
        task_id=task_id,
        task_name=task_name,
        objective=objective,
        task_type=task_type,
        client_request_id=client_request_id,
        scientific_configuration=scientific_configuration,
        records_limit=records_limit,
        records_offset=records_offset,
        config_version=config_version,
    )
    if isinstance(result, dict) and result.get("ok") and result.get("context_handle"):
        note = (
            "This context is open. Do not call context_resolve again. "
            "Pass this context_handle on the next tool. "
            "A new task uses action new_task. create is not an action."
        )
        return {
            "continuation": {
                "context_open": True,
                "context_handle": result.get("context_handle"),
                "task_id": result.get("task_id"),
                "do_not_call_again": "context_resolve",
                "next": note,
            },
            **result,
            "next": note,
        }
    if isinstance(result, dict) and result.get("error") == "action_invalid":
        failed = dict(result)
        failed["next"] = (
            "action must be open, new_task, list, records, resume, switch, update, or close_task. "
            "Do not retry the same invalid action."
        )
        return failed
    return result


@mcp.tool()
def confirmation_policy(
    waive: list[str] | None = None,
    restore: list[str] | None = None,
) -> dict[str, Any]:
    """List confirmation content, or name a waiver.

    ``ask`` is the content. ``user_confirmations`` is how it is asked: one plan
    sign-off, plus ``download_inputs`` only when demo packages are not on disk.
    Before that plan, do not ask the user to confirm any other workflow run.
    Every gate still applies on this call unless
    ``waived_gates`` names it. Nothing is written, and the next call does not
    inherit a waiver.

    Pass ``waive=[...]`` when the user said they do not need those questions —
    returns the same payload the former ``waive_confirmations`` tool returned.
    Pass those names again as ``waived_gates`` on later tool calls. ``restore``
    only reports that questions stay on (waivers are not stored).
    """
    if waive:
        return _waive_confirmations(waive)
    if restore is not None:
        return _restore_confirmations(restore)
    return _view_confirmation_policy()


def waive_confirmations(gates: list[str]) -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``confirmation_policy(waive=...)``."""
    return _waive_confirmations(gates)


def restore_confirmations(gates: list[str] | None = None) -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``confirmation_policy(restore=...)``."""
    return _restore_confirmations(gates)


def _setup_gate(tool: str, *, stage: str | None = None, caller: str | None = None) -> dict[str, Any] | None:
    return setup_gate(tool, stage=stage, caller=caller)


def _write_run_spec(
    ex: Any,
    run_dir: str,
    payload: dict[str, Any],
    *,
    source: str,
    job_stage: str | None = None,
    workflow_stage_labels: list[str] | None = None,
    request_plan: dict[str, Any] | None = None,
) -> Any:
    """Write spec.json and job_scope.json with the same resolved workflow scope."""
    merged, scope_record = finalize_spec_payload(
        payload,
        source=source,
        request_plan=request_plan if request_plan is not None else (current_request_plan() or {}),
        job_stage=job_stage,
        workflow_stage_labels=workflow_stage_labels,
    )
    scope_written = persist_job_scope(ex, run_dir, scope_record)
    if not scope_written.ok:
        return scope_written
    return ex.write_file(f"{run_dir.rstrip('/')}/spec.json", json.dumps(merged, indent=2))


@mcp.tool()
def assess_external_footprint(
    footprint_bed: str,
    peaks: str | None = None,
    calling_track: str | None = None,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    annotations: str | None = None,
    metrics_axis: str = "footprint_auprc",
    col4_has_tf_labels: bool | None = None,
    caller_alias: str | None = None,
    genome: str | None = None,
    probe: bool = True,
) -> dict[str, Any]:
    """Validate user-supplied footprint BED and/or track before benchmark-style evaluate.

    Probes the execution host for path existence, lists score tracks beside the
    BED on that same host, and reads a sidecar summary when present. Samples the
    BED (first ~500 rows) to suggest ``motif`` vs ``motif_import`` and lists
    ``questions_for_user`` when ambiguous (col4 labels, score direction, ChIP path).
    Does not submit jobs.
    """
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    build = explicit_genome_build(genome)
    if not build:
        return genome_clarification_needed()
    paths = [p for p in (footprint_bed, peaks, calling_track, chip_bed, tf_list, annotations) if p]
    exists = _exec_exists_map(paths) if probe else {}
    bed_text: str | None = None
    if probe and exists.get(footprint_bed):
        res = _executor().read_file(footprint_bed, max_bytes=256_000)
        if res.ok and res.stdout:
            bed_text = res.stdout
    bed_neighbors = _bed_neighbors_for_footprint(footprint_bed, probe=probe)
    return _assess_external_footprint(
        footprint_bed=footprint_bed,
        peaks=peaks,
        calling_track=calling_track,
        chip_bed=chip_bed,
        tf_list=tf_list,
        annotations=annotations,
        metrics_axis=metrics_axis,
        col4_has_tf_labels=col4_has_tf_labels,
        caller_alias=caller_alias,
        genome=build,
        exists=exists if probe else None,
        bed_text=bed_text,
        bed_neighbors=bed_neighbors,
    )


@mcp.tool()
def check_external_evaluate_readiness(
    footprint_bed: str,
    peaks: str | None = None,
    calling_track: str | None = None,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    metrics_axis: str = "footprint_auprc",
    genome: str | None = None,
    probe: bool = True,
) -> dict[str, Any]:
    """Preflight external evaluate: user BED/track + shared FIMO/refs (no registry caller).

    Run after ``assess_external_footprint`` and before ``plan_external_evaluate`` / ``run_downstream``.
    """
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    build = explicit_genome_build(genome)
    if not build:
        return genome_clarification_needed()
    paths = [p for p in (footprint_bed, peaks, calling_track, chip_bed, tf_list, CFG.fimo_root) if p]
    exists = _exec_exists_map(paths) if probe else {}

    def _img_ok(img: str) -> bool:
        return exists.get(img, False) if probe else True

    if probe:
        from .runs import load_analyses, resolve_image

        analyses = load_analyses()
        for stage in ("motif", "evaluate", "mpbs_peak"):
            cont = (analyses.get(stage) or {}).get("container") or {}
            img, _ = resolve_image(CFG, cont)
            if img and img.startswith("/") and img not in exists:
                exists.update(_exec_exists_map([img]))

    bed_neighbors = _bed_neighbors_for_footprint(footprint_bed, probe=probe)
    return _check_external_evaluate_readiness(
        CFG,
        footprint_bed=footprint_bed,
        peaks=peaks,
        calling_track=calling_track,
        chip_bed=chip_bed,
        tf_list=tf_list,
        fimo_root=CFG.fimo_root,
        metrics_axis=metrics_axis,
        genome=build,
        exists=exists if probe else None,
        probe_images=probe,
        image_exists=_img_ok if probe else None,
        bed_neighbors=bed_neighbors,
    )


@mcp.tool()
def plan_external_evaluate(
    out_name: str,
    footprint_bed: str,
    peaks: str | None = None,
    calling_track: str | None = None,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    annotations: str | None = None,
    metrics_axis: str = "footprint_auprc",
    motif_stage: str | None = None,
    caller_alias: str | None = None,
    col4_has_tf_labels: bool | None = None,
    confirm_external_evaluate: bool = False,
    confirm_metrics_axis: bool = False,
    genome: str | None = None,
    probe: bool = True,
) -> dict[str, Any]:
    """Plan motif → evaluate → optional mpbs_peak for user-supplied footprint outputs.

    Refuses until the user confirms external evaluate and the evaluate metric axis
    (same policy as ``prompt_evaluate_metric_choice``). Returns an ordered ``steps`` list
    for ``run_downstream``; does not submit.
    """
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    build = explicit_genome_build(genome)
    if not build:
        return genome_clarification_needed()
    assess = assess_external_footprint(
        footprint_bed=footprint_bed,
        peaks=peaks,
        calling_track=calling_track,
        chip_bed=chip_bed,
        tf_list=tf_list,
        annotations=annotations,
        metrics_axis=metrics_axis,
        col4_has_tf_labels=col4_has_tf_labels,
        caller_alias=caller_alias,
        genome=build,
        probe=probe,
    )
    motif_ambiguous = str(assess.get("motif_stage_proposed") or "").endswith("?")
    gate = _plan_external_evaluate_gate(
        confirm_external_evaluate=confirmation_satisfied(
            "external_evaluate", confirm_external_evaluate,
        ),
        confirm_metrics_axis=confirmation_satisfied("metrics_axis", confirm_metrics_axis),
        metrics_axis=metrics_axis,
        assessment_ok=bool(assess.get("ok")),
        unanswered_questions=(assess.get("questions_for_user") or []) if motif_ambiguous else None,
    )
    if gate:
        return {**gate, "assess": assess}
    gt_plan: dict[str, Any] | None = None
    if metrics_axis in ("footprint_auprc", "both"):
        gt_plan = _plan_evaluate_ground_truth(
            CFG,
            chip_bed=chip_bed,
            tf_list=tf_list,
            chip_bed_user=bool(chip_bed),
            tf_list_user=bool(tf_list),
            cache_root_user=False,
        )
        if gt_plan.get("needs_confirmation"):
            return {
                "ok": False,
                "needs_confirmation": True,
                "error": "evaluate ground truth not staged — complete planning first",
                "evaluate_ground_truth_plan": gt_plan,
                "assess": assess,
                "next": gt_plan.get("next_steps"),
            }
    workflow = _plan_external_evaluate_workflow(
        out_name=out_name,
        footprint_bed=footprint_bed,
        peaks=peaks,
        calling_track=calling_track,
        chip_bed=chip_bed,
        tf_list=tf_list,
        annotations=annotations,
        metrics_axis=metrics_axis,
        motif_stage=motif_stage,
        caller_alias=caller_alias,
        col4_has_tf_labels=col4_has_tf_labels,
        assess=assess,
        genome=build,
    )
    out = {**workflow, "assess": assess}
    if gt_plan:
        out["evaluate_ground_truth_plan"] = gt_plan
        resolved = gt_plan.get("resolved") or {}
        for step in out.get("steps") or []:
            if step.get("stage") == "evaluate":
                extra = dict((step.get("args") or {}).get("extra") or {})
                if resolved.get("cache_root"):
                    extra["cache_root"] = resolved["cache_root"]
                if resolved.get("tf_list") and not tf_list:
                    step.setdefault("args", {})["tf_list"] = resolved["tf_list"]
                if extra:
                    step.setdefault("args", {})["extra"] = extra
    return out


@mcp.tool()
def describe_analysis_stage(stage: str) -> dict[str, Any]:
    """Return ``registry/analyses.yaml`` entry for a downstream or prep stage."""
    entry = load_analyses().get(stage.strip())
    if not entry:
        from .runs import DOCUMENTED_DOWNSTREAM_STAGES, PREP_STAGES, REFERENCE_STAGES
        known = sorted(
            set(DOCUMENTED_DOWNSTREAM_STAGES) | set(PREP_STAGES) | set(REFERENCE_STAGES)
        )
        return {"ok": False, "error": f"unknown stage '{stage}'", "known_stages": known}
    images = collect_entry_images(CFG, entry, stage=stage.strip(), self_label=stage.strip())
    return {
        "ok": True,
        "stage": stage,
        "command_status": entry.get("command_status"),
        "notes": entry.get("notes"),
        "caveats": entry.get("caveats"),
        "inputs": entry.get("inputs"),
        "outputs": entry.get("outputs"),
        "container": entry.get("container"),
        "images": images,
    }


@mcp.tool()
def plan_mpbs_backend(caller: str) -> dict[str, Any]:
    """Show MCP vs HPC peak MPBS backend for a registry caller (TOOL_MPBS + RGT-HINT mpbs_tc)."""
    from .evaluate_mpbs import resolve_mpbs_backend

    plan = resolve_mpbs_backend(caller)
    if not plan.get("ok"):
        return plan
    return {"ok": True, "distinction": _explain_evaluate_vs_mpbs(), **plan}


@mcp.tool()
def recommend_caller(assay: str, depth: str | None = None, speed: str | None = None,
                     compute: str | None = None, goal: str | None = None,
                     top_k: int = 5, bam: str | None = None,
                     peaks: str | None = None,
                     max_wall_hours: float | None = None,
                     max_mem_gb: float | None = None,
                     gpu_available: bool | None = None,
                     objectives: list[str] | None = None,
                     priorities: list[str] | None = None,
                     tradeoffs_ok: bool | None = None,
                     comparison: str | None = None,
                     primary: str | None = None,
                     secondary: str | None = None,
                     acceptable_loss: float | None = None,
                     n_reads: float | None = None,
                     n_fragments: float | None = None,
                     n_barcodes: float | None = None,
                     n_cut_sites: float | None = None,
                     n_tfs: float | None = None,
                     cell_line: str | None = None,
                     scientific_objective: str | None = None,
                     computational_priority: str | None = None,
                     weight_accuracy: float | None = None,
                     weight_robustness: float | None = None,
                     weight_time: float | None = None,
                     weight_memory: float | None = None,
                     strategy: str | None = None,
                     include_custom: bool = False) -> dict[str, Any]:
    """Recommend footprint callers from recorded benchmark cells.

    When ``strategy`` is omitted, show ``strategy_groups`` as two lists. Each
    list is the frozen cohort for that assay: eight motif-agnostic callers and
    seven motif-informed callers. A missing accuracy, robustness, time, or
    memory value is the worst percentile in that component. The caller stays
    in the list. Do not drop a caller for a GPU requirement or a missing
    curve, and do not show a shorter list than the cohort. Another method
    joins only when ``include_custom`` is true. Optionally call
    ``prompt_fixed_choice(slot='motif_strategy')`` or pass
    ``strategy='motif-agnostic'|'motif-informed'``
    to narrow before the user confirms a caller for ``prepare_run``.

    Every single ``goal`` uses the same weight table and ``preference_score``.
    Motif-agnostic and motif-informed callers are always scored apart, including
    Pareto, priorities, and a tolerance band. ``strategy`` names one method category.
    ``balanced`` is the Integrated Score-aligned mix
    (accuracy 0.60, robustness 0.20, time 0.10, memory 0.10). Those four numbers
    are the six Accuracy metrics and two Robustness metrics at 0.10 each, plus
    time and memory at 0.10. Each component is the normalized Borda point
    ``(n - k + 1) / n``, with rank 1 best and ties sharing the average rank.
    The frozen Integrated Score number is not a term.
    ``accuracy``, ``robustness``, ``speed``, and ``memory`` put weight 0.80 on
    that axis and split the remaining 0.20 across the other axes in the same
    6:2:1:1 ratio. ``accuracy`` averages all six Accuracy metrics, including
    Per-TF footprint AUPRC. There is no separate ``auprc`` goal.
    ``accuracy_only``, ``robustness_only``, ``speed_only``, and ``memory_only``
    put weight 1 on that axis. An omitted goal
    asks the user. ``objectives`` and ``priorities`` are preference weights
    unless ``comparison='pareto'`` or ``comparison='lexicographic'``.
    ``tradeoffs_ok`` true also requests the Pareto set. An ordered list gives
    the first axis weight 0.70 and splits 0.30 across the rest. An unordered
    list shares the weight equally. Pass ``gpu_available``,
    ``max_wall_hours``, and ``max_mem_gb`` explicitly when the user stated them.

    Do not re-rank the returned list. If ``suggested_caller`` is null, report
    the tie or the empty set. Ranking tables use the everyday method name.
    ``RGT-HINT`` is that name; ``HINT`` is the registry id. One objective is ``goal``. Several named axes use
    preference weights unless ``comparison`` requests Pareto or lexicographic order.
    ``scientific_objective`` and ``computational_priority`` do not score.
    Four explicit weights, when all are set and sum to 1, use the same score.

    Pass bam=/peaks= to rank against the DATA rather than against declarations.
    Without them every field below is a claim: "depth: low" is a guess, and whether
    a footprint is detectable depends on cuts per peak base, not on a word. Given
    the files, this profiles them first (see inspect_inputs), substitutes the
    measured depth, and reports in `input_findings` wherever the data contradicted
    what was declared — including an assay label that the fragment-size profile
    does not support, which matters because that label selects the +4/-5 cut
    correction every driver applies.

    Args:
        assay: assay type (ATAC-seq, DNase-seq, scATAC-seq, deaminase-based assay).
        depth: optional benchmark percentage ("100pct".."5pct"). A new library has
            no such percentage; pass n_reads or n_fragments instead.
        n_reads: mapped read count of the user's library.
        n_fragments: fragment count. For bulk assays this is compared with the
            published read totals. For scATAC the grid is barcodes, so pass
            n_barcodes.
        n_barcodes: scATAC barcode count, matched to the published K562/GM12878 grids.
        n_cut_sites: optional cut-site count. It is not converted into reads.
            Deaminase time uses the library read count against the published
            totals, K562 105000000 and GM12878 250000000. A pseudo-cutsite BAM
            is not required for that estimate.
        n_tfs: motifs this run will scan. A motif-informed wall measured on the
            cell line's benchmark panel is scaled by this count over that panel.
            Peak memory is not scaled: motifs are scanned on the same signal.
        cell_line: K562 or GM12878. Depth calibration uses only that published curve.
            Omitted: file metadata from ``bam``/``peaks`` profiling when given. If
            sources disagree, or none is known, no curve is selected.
        speed: "fast", "slow", or None/"any".
        compute: "cpu", "gpu", or None/"any".
        goal: balanced | accuracy | robustness | speed | memory.
            Omitted: no caller is ranked until the user chooses an objective.
        objectives: named axes. Default: equal preference weights. Pareto only with comparison='pareto'.
        priorities: named axes in order. Default: first axis weight 0.70, the rest share 0.30.
            Lexicographic tie-break only with comparison='lexicographic'.
        tradeoffs_ok: true requests the Pareto set.
        comparison: omit for preference weights. 'pareto' or 'lexicographic' only when the user asks for that comparison.
        gpu_available: false marks a GPU caller infeasible for this run.
            ChromBPNet and scPrinter stay in the motif-agnostic eight. Their
            recorded numbers still enter the percentile.
        top_k: display cap for a non-preference list. A preference list returns
            every member of the frozen cohort.
        max_wall_hours: a recorded runtime above this cap marks that caller
            infeasible for this run. A missing runtime is the worst time score
            and the caller stays in the cohort.
        max_mem_gb: a recorded peak memory above this cap marks that caller
            infeasible for this run. A missing peak memory is the worst memory
            score and the caller stays in the cohort.
        bam: optional alignment/fragments file to profile.
        peaks: optional peak file; needed for a depth figure that means anything,
            since a read count without a peak-base denominator does not.
        strategy: ``motif-agnostic``, ``motif-informed``, or ``any``/omit for split groups.
        include_custom: include user-provided methods (registry/user_tools.yaml).
            Default False: user methods are never recommended unless you ask, so a
            custom method cannot silently displace a benchmarked one. They always
            remain runnable by name and visible in ``list_callers``/``compare_methods``.
    """
    profile = None
    if bam or peaks:
        p = inspect_inputs(bam=bam, peaks=peaks, assay=assay)
        if p.get("ok"):
            profile = p
    ranked = _recommend(_registry(), _benchmark(), assay=assay, depth=depth, speed=speed,
                      compute=compute, goal=goal, top_k=top_k, profile=profile,
                      catalog=load_catalog(CFG.benchmark_catalog),
                      max_wall_hours=max_wall_hours, max_mem_gb=max_mem_gb,
                      gpu_available=gpu_available, objectives=objectives,
                      priorities=priorities, tradeoffs_ok=tradeoffs_ok,
                      comparison=comparison,
                      primary=primary, secondary=secondary, acceptable_loss=acceptable_loss,
                      n_reads=n_reads, n_fragments=n_fragments, n_barcodes=n_barcodes,
                      n_cut_sites=n_cut_sites,
                      n_tfs=n_tfs, cell_line=cell_line,
                      scientific_objective=scientific_objective,
                      computational_priority=computational_priority,
                      weight_accuracy=weight_accuracy,
                      weight_robustness=weight_robustness,
                      weight_time=weight_time,
                      weight_memory=weight_memory,
                      strategy=strategy, include_custom=include_custom,
                      q_table_draft=None)
    if not isinstance(ranked, dict):
        return ranked
    decision = _caller_decision(ranked)
    return {
        **ranked,
        "recommendation_status": decision["recommendation_status"],
        "continuation": decision,
        "next": decision["next"],
    }


def _caller_decision(ranked: dict[str, Any]) -> dict[str, Any]:
    """State the recommendation without changing its ranking.

    ``recommended`` is one named ``suggested_caller``. A tie, two method
    categories, or a missing objective is not a caller the model may pick.
    """
    raw = ranked.get("suggested_caller")
    suggested = raw.strip() if isinstance(raw, str) and raw.strip() else None
    tied = [str(name) for name in (ranked.get("tied_callers") or []) if str(name).strip()]
    objective = str(ranked.get("objective_status") or "")
    leaders: list[dict[str, str]] = []
    groups = ranked.get("strategy_groups") or {}
    if isinstance(groups, dict):
        for name, rows in groups.items():
            caller = ""
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                caller = str(rows[0].get("caller") or "")
            elif isinstance(rows, dict):
                caller = str(rows.get("suggested_caller") or "")
            if caller:
                leaders.append({"strategy": str(name), "caller": caller})
    if ranked.get("preference_required") or objective == "missing":
        status = "insufficient_input"
        missing = ["goal"]
        text = (
            "No caller was ranked because no objective was given. "
            "Do not call list_callers. Do not call recommend_caller again until "
            "the user supplies a goal. Ask for balanced, accuracy, robustness, "
            "speed, or memory, or call prompt_fixed_choice with slot "
            "recommendation_preference. Do not set confirm=True and do not "
            "call prepare_demo."
        )
    elif suggested and not tied:
        status = "recommended"
        missing = []
        text = (
            f"One caller is suggested: {suggested}. Do not call list_callers. "
            "Do not re-rank the list and do not choose a different caller. "
            "Naming this caller does not confirm the run. Call plan_request once "
            f"with caller {suggested}, the same scenario and strategy, confirm omitted "
            "or false, and the same context_handle. Show what_this_run_is.markdown_table "
            "every time before the user decides. Keep every row. Then show downloads_and_prep.markdown_table, the plan, the step schedule, "
            "the estimate table, the method settings, and the scope fields. "
            "Environment setup and preprocessing are two different major steps. "
            "List only steps that will run. A finished or skipped step is not listed. "
            "The plan is complete only with the Q question table (Table A, every Q1–Q21 parameter row) "
            "and the E question table (Table B, every E row or an empty table), demo or not. "
            "Then stop so the user can confirm execution or request a change. Do not pass "
            "confirm=True until the user has confirmed that complete plan."
        )
    elif tied:
        status = "multiple_candidates"
        missing = ["caller"]
        text = (
            "These callers tie: " + ", ".join(tied) + ". "
            "Do not pick the first. Do not call list_callers. "
            "Ask the user which caller to use. Do not set confirm=True until they name one."
        )
    elif len(leaders) > 1:
        status = "needs_user_choice"
        missing = ["strategy"]
        shown = "; ".join(f"{row['strategy']} {row['caller']}" for row in leaders)
        text = (
            f"Separate method categories have their own leaders ({shown}). "
            "Neither leader is the single recommendation. Do not call list_callers. "
            "Do not confirm a caller. Ask the user for motif-agnostic or "
            "motif-informed, or call prompt_fixed_choice with slot motif_strategy."
        )
    elif not (ranked.get("recommendations") or leaders):
        status = "no_compatible_caller"
        missing = []
        text = (
            "No compatible caller was ranked. Do not call list_callers to invent one. "
            "Report the constraint that removed every caller. Do not prepare a demo."
        )
    else:
        status = "needs_user_choice"
        missing = ["caller"]
        text = (
            "The result does not name one caller. Do not call list_callers. "
            "Ask the user which caller to use. Do not set confirm=True until they name one."
        )
    return {
        "recommendation_status": status,
        "suggested_caller": suggested,
        "tied_callers": tied,
        "leaders": leaders,
        "missing": missing,
        "do_not_call": ["list_callers"],
        "next": text,
    }


@mcp.tool()
def compare_callers(callers: list[str], assay: str | None = None,
                    depth: str | None = None) -> dict[str, Any]:
    """Compare named shipped callers. This does not rank or choose one.

    Returns registry attributes and recorded benchmark metrics for the names
    given. It does not submit a job, does not predict wall time or memory for
    a new library, and does not read a user method's ``metrics.json``.
    To choose a caller, use ``recommend_caller``. To include a user method or
    a finished run directory, use ``compare_methods``. To execute a published
    dataset, use ``benchmark_caller``.
    """
    reg = _registry()
    bench = _benchmark()
    rows = []
    for raw_name in callers:
        name = _canon_registry_name(reg, raw_name)
        info = get_caller(reg, name)
        metrics = {}
        if bench.is_measured:
            for m in bench.metric_directions:
                v = bench.metric_value(name, m, assay=assay, depth=depth)
                if v is not None:
                    metrics[m] = round(v, 4)
        rows.append({
            "caller": name, "strategy": info.get("strategy"), "compute": info.get("compute"),
            "assays": info.get("assays"), "maturity": info.get("maturity"),
            "origin": info.get("origin", "shipped"),
            "metrics": metrics, "caveats": info.get("caveats", []),
        })
    return {
        "measured": bench.is_measured,
        "assay": assay,
        "depth": depth,
        "metrics_role": "recorded_benchmark_metrics",
        "resource_decision": "not_included",
        "callers": rows,
    }


# --------------------------------------------------------------------------
# User-provided methods (registry/user_tools.yaml + registry/user_images.yaml)
# --------------------------------------------------------------------------
def _user_evaluate_metrics(run_dir: str | None) -> tuple[dict[str, Any], str]:
    """Recorded evaluate numbers for a user method, if a run dir was supplied."""
    if not run_dir:
        return {}, "no run_dir given"
    path = f"{str(run_dir).rstrip('/')}/evaluate/metrics.json"
    res = _executor().read_file(path, max_bytes=None)
    if not res.ok:
        return {}, f"no readable {path}"
    try:
        data = json.loads(res.stdout)
    except (ValueError, TypeError):
        return {}, f"unreadable {path}"
    if not isinstance(data, dict):
        return {}, f"unexpected {path}"
    auprc = data.get("auprc_per_tf_median")
    if auprc is None:
        auprc = data.get("auprc_global")
    out: dict[str, Any] = {}
    if isinstance(auprc, (int, float)):
        out["auprc"] = round(float(auprc), 4)
    for src, dst in (("n_tfs", "n_tfs"), ("auprc_per_tf_weighted", "auprc_weighted")):
        if isinstance(data.get(src), (int, float)):
            out[dst] = round(float(data[src]), 4)
    return out, path


_MEM_UNIT_GB = {"B": 1 / (1024 ** 3), "K": 1 / (1024 ** 2), "M": 1 / 1024,
                "G": 1.0, "T": 1024.0}


def _parse_slurm_usage(text: str) -> dict[str, Any]:
    """ElapsedRaw + MaxRSS (parsable sacct) -> wall_hours / peak_mem_gb."""
    from .job_runtime_metrics import parse_slurm_sacct_usage

    return parse_slurm_sacct_usage(text)


def _spill_account_kb(run_dir: str | None) -> int:
    """KiB recorded by drivers/_lib/account_spill.py (RSS + temp directory)."""
    if not run_dir:
        return 0
    path = str(run_dir).rstrip("/") + "/spill_account_kb"
    res = _executor().run(f"cat {shlex.quote(path)} 2>/dev/null")
    if not getattr(res, "ok", False):
        return 0
    token = (getattr(res, "stdout", "") or "").strip().split()
    if not token or not token[0].isdigit():
        return 0
    return int(token[0])


def _slurm_job_metrics(job_id: str | None) -> dict[str, Any]:
    """Measured wall time / peak memory for one Slurm job (empty when unavailable)."""
    from .job_runtime_metrics import slurm_job_metrics

    return slurm_job_metrics(job_id or "", _executor().run)


def _operational_runtime_collect(
    *,
    run_dir: str | None,
    job_id: str,
    status: dict[str, Any],
) -> dict[str, Any] | None:
    """Shared job-completion hook for operational resource learning (idempotent)."""
    from .job_runtime_metrics import collect_measured_resources
    from .resource_engine.runtime_collector import maybe_collect_operational_runtime

    if not run_dir:
        return None
    ex = _executor()
    scheduler = status.get("scheduler")
    if not scheduler:
        jf = ex.read_file(f"{run_dir.rstrip('/')}/job.json", max_bytes=None)
        if jf.ok and jf.stdout.strip():
            try:
                scheduler = (json.loads(jf.stdout) or {}).get("scheduler")
            except (ValueError, TypeError):
                scheduler = None
    measured = collect_measured_resources(
        job_id=job_id,
        run_dir=run_dir,
        scheduler=scheduler or CFG.execution.scheduler,
        run_command=ex.run,
        read_file=ex.read_file,
    )
    view = {
        key: measured[key]
        for key in (
            "wall_hours", "wall_source", "wall_reliability",
            "peak_mem_gb", "memory_source", "memory_reliability",
        )
        if measured.get(key) is not None
    }
    collected = maybe_collect_operational_runtime(
        run_dir=run_dir,
        job_id=job_id,
        status=status,
        measured=measured,
        run_command=ex.run,
        read_file=ex.read_file,
    )
    if isinstance(collected, dict):
        collected["measured"] = view
        return collected
    return {"measured": view} if view else None


@mcp.tool()
def compare_methods(methods: list[str] | None = None, assay: str | None = None,
                    depth: str | None = None, include_custom: bool = True,
                    runs: dict[str, str] | None = None,
                    job_ids: dict[str, str] | None = None) -> dict[str, Any]:
    """Comparison table of user-provided methods against existing (shipped) ones.

    Shipped callers are scored from the baked benchmark catalog (Per-TF footprint AUPRC,
    recorded Core time and Peak memory). A user method has no baked row, so its
    numbers are read from a recorded ``<run_dir>/evaluate/metrics.json`` when
    ``runs={method: run_dir}`` is given; otherwise its metrics are null and
    ``measured`` is false. Rows are tagged ``origin`` so a user number is never
    confused with a published one.

    User methods are never auto-recommended; see ``recommend_caller(include_custom=)``.

    Args:
        methods: names to compare. Default: every in-ranking shipped caller plus
            every user method (when ``include_custom``).
        assay: restrict recorded/baked metrics to one assay.
        depth: restrict baked metrics to a benchmark depth ("100pct".."5pct").
        include_custom: include user methods in the default set.
        runs: ``{method_name: run_dir}`` on the execution host for user methods,
            whose ``evaluate/metrics.json`` supplies the AUPRC column.
        job_ids: ``{method_name: slurm_job_id}``; each job's measured wall time and
            peak memory (``sacct``) fill the timing columns. Works for shipped
            methods too (measured on this cluster, kept separate from the catalog).
    """
    reg = _registry()
    catalog = load_catalog(CFG.benchmark_catalog)
    if methods:
        names = []
        missing = []
        for m in methods:
            try:
                names.append(_canon_registry_name(reg, m))
            except KeyError:
                missing.append(m)
        if missing:
            return {"ok": False, "error": f"unknown method(s): {', '.join(missing)}",
                    "known": sorted(reg)}
    else:
        names = [n for n, i in reg.items()
                 if i.get("origin") == "user" or i.get("in_ranking")]
    if not include_custom:
        names = [n for n in names if reg.get(n, {}).get("origin") != "user"]

    rows = []
    for name in names:
        info = reg[name]
        origin = info.get("origin", "shipped")
        metrics: dict[str, Any] = {
            "integrated_score": None, "accuracy": None, "per_tf_auprc": None, "auprc": None,
            "robustness": None, "scalability": None, "wall_hours": None, "peak_mem_gb": None,
        }
        source = "none"
        if origin == "user":
            recorded, where = _user_evaluate_metrics((runs or {}).get(name))
            metrics.update(recorded)
            source = where if recorded else "not measured"
        elif catalog.available:
            stats = catalog.benchmark_evidence(name, assay, depth)
            for key in ("integrated_score", "accuracy", "per_tf_auprc", "robustness",
                        "scalability", "wall_hours", "peak_mem_gb"):
                metrics[key] = stats.get(key)
            metrics["auprc"] = stats.get("per_tf_auprc")
            source = "benchmark_composite"
        timing = _slurm_job_metrics((job_ids or {}).get(name))
        metrics.update(timing)
        spill_kb = _spill_account_kb((runs or {}).get(name))
        if spill_kb:
            from mcp_footprint.spill_account import accounted_peak_mem_gb

            metrics["peak_mem_gb"] = accounted_peak_mem_gb(metrics.get("peak_mem_gb"), spill_kb)
            source = f"{source}+spill"
        if timing:
            source = f"{source}+sacct" if source not in ("none", "not measured") else "sacct"
        rows.append({
            "method": name,
            "origin": origin,
            "strategy": info.get("strategy"),
            "compute": info.get("compute"),
            "assays": info.get("assays"),
            "maturity": info.get("maturity"),
            "command_status": info.get("command_status"),
            **metrics,
            "metric_source": source,
            "measured": source not in ("none", "not measured") and any(
                v is not None for k, v in metrics.items() if k != "robustness"),
        })
    return {
        "ok": True,
        "assay": assay,
        "depth": depth,
        "catalog_available": catalog.available,
        "columns": ["method", "origin", "strategy", "compute", "integrated_score", "accuracy",
                    "per_tf_auprc", "robustness", "scalability", "wall_hours",
                    "peak_mem_gb", "metric_source", "measured"],
        "rows": rows,
        "note": ("Shipped rows are frozen benchmark composite columns. Per-TF footprint AUPRC is the "
                 "composite-table column, not evaluate auprc_per_tf_median. This table "
                 "does not rank methods. User rows are measured only when a run_dir "
                 "with evaluate/metrics.json is supplied."),
    }


@mcp.tool()
def user_method_status() -> dict[str, Any]:
    """Show user-method overlay files, registered methods, and contract problems.

    Reads ``registry/user_tools.yaml`` (override: ``FOOTPRINT_MCP_USER_REGISTRY``)
    and ``registry/user_images.yaml`` (override: ``FOOTPRINT_MCP_USER_IMAGES``).
    Run after hand-editing an overlay, or before ``prepare_run`` with a user method.
    """
    return _user_method_status(CFG)


@mcp.tool()
def validate_custom_method(name: str, definition: dict[str, Any]) -> dict[str, Any]:
    """Dry-run validate a user method against the standard input contract.

    Reports every violation without writing anything. A valid method declares the
    standard input (``bam``), writes ``{outdir}/footprints.bed``, names a container
    image for the active runtime, and uses only placeholders the renderer supplies.

    Args:
        name: the method name it will be registered under.
        definition: the full registry entry (same schema as registry/tools.yaml).
    """
    from .runs import KNOWN_PLACEHOLDERS
    from .user_methods import normalized_method_entry

    normalized = normalized_method_entry(CFG, definition)
    problems = _validate_method_entry(name, normalized,
                                      known_placeholders=KNOWN_PLACEHOLDERS)
    return {
        "ok": not problems,
        "name": name,
        "problems": problems,
        "normalized_definition": normalized,
        "contract_template": _user_method_contract(),
        "next": ("definition is valid — call register_custom_method(name, definition, "
                 "confirm=True) to add it" if not problems
                 else "fix the problems above and re-validate; see contract_template"),
    }


@mcp.tool()
def register_custom_method(name: str, definition: dict[str, Any],
                           overwrite: bool = False,
                           confirm: bool = False) -> dict[str, Any]:
    """Register a complete, runnable user method in the overlay file.

    The method is validated first; nothing is written when validation fails. It
    becomes runnable by name (``prepare_run`` / ``submit_job`` / ``benchmark_caller``)
    with the standard downstream (timing + motif/evaluate). It is NOT auto-recommended.

    Args:
        name: method name. Overriding a shipped caller requires overwrite=True and
            only edits the overlay — registry/tools.yaml is never modified.
        definition: the full registry entry (see validate_custom_method).
        overwrite: replace an existing user method (or override a shipped name).
        confirm: must be True — the user has reviewed and approved this write.
    """
    from .runs import KNOWN_PLACEHOLDERS
    from .user_methods import normalized_method_entry

    if not confirm:
        normalized = normalized_method_entry(CFG, definition)
        preview = _user_method_status(CFG)  # cheap; surfaces existing files
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "not written: pass confirm=True after the user approves",
            "name": name,
            "would_write_to": str(preview.get("user_registry_paths") or []),
            "target_file": str(_primary_user_registry_path(CFG)),
            "problems": _validate_method_entry(name, normalized,
                                               known_placeholders=KNOWN_PLACEHOLDERS),
        }
    try:
        dest = _write_user_method(CFG, name, definition, overwrite=overwrite)
    except (ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc), "name": name}
    registered = _register_custom_method_config(CFG)
    return {
        "ok": True,
        "name": name,
        "file": str(dest),
        "registered_user_methods": registered["custom_callers"],
        "next": ("Call user_method_status() to confirm, then prepare_run(caller=…) or "
                 "benchmark_caller(caller=…) for timing + evaluate."),
    }


@mcp.tool()
def unregister_custom_method(name: str, confirm: bool = False) -> dict[str, Any]:
    """Remove a user method from the overlay file. Shipped callers are refused."""
    if not confirm:
        return {"ok": False, "needs_confirmation": True,
                "error": "not removed: pass confirm=True after the user approves",
                "name": name}
    try:
        dest = _remove_user_method(CFG, name)
    except (ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc), "name": name}
    registered = _register_custom_method_config(CFG)
    return {"ok": True, "name": name, "file": str(dest),
            "registered_user_methods": registered["custom_callers"]}


# --------------------------------------------------------------------------
# Execution tools
# --------------------------------------------------------------------------
@mcp.tool()
def plan_prep_chain(
    assay: str,
    caller: str | None = None,
    bam: str | None = None,
    fragments: str | None = None,
    fastq_r1: str | None = None,
    input_kind: str | None = None,
    pseudocutsite_profile: str | None = None,
    downsample_pct: int = 100,
    downsample_seed: int = 0,
    paired_scatac: bool | None = None,
) -> dict[str, Any]:
    """Ordered upstream prep stages before ``prepare_run``.

    MCP does not run this chain inside ``prepare_run`` — call ``run_prep`` /
    ``run_peak_calling`` for each listed stage, then ``prepare_run`` → ``submit_job``.
    See ``docs/prep_chain_benchmark_parity.md``.

    Args:
        assay: DNase-seq | ATAC-seq | scATAC | deaminase. ``pseudo-cutsite`` is the
            deaminase adaptation token for a synthetic cut-site BAM, not a separate assay.
        caller: registry caller. ACCESS-ATAC on deaminase skips pseudocutsite and
            reads the original BAM; on DNase-seq and ATAC-seq it uses the bulk path.
            Motif-import callers affect the downstream motif stage name in the plan.
        bam / fragments / fastq_r1: used to infer ``input_kind`` when not set.
        pseudocutsite_profile: footprint | expanded (cut-site callers on deaminase)
            | access_raw (ACCESS-ATAC on deaminase).
        downsample_pct / downsample_seed: match benchmark down_sampling (100 = none).
        paired_scatac: scATAC library BAM uses BEDPE when true.
    """
    ik = input_kind or infer_input_kind(bam=bam, fragments=fragments, fastq_r1=fastq_r1)
    plan = _plan_prep_chain(
        assay=assay,
        caller=caller,
        input_kind=ik,
        pseudocutsite_profile=pseudocutsite_profile,
        downsample_pct=downsample_pct,
        downsample_seed=downsample_seed,
        paired_scatac=paired_scatac,
    )
    return plan


@mcp.tool()
def plan_cut_shift(assay: str, bam: str | None = None, peaks: str | None = None,
                   pre_shifted: str | None = None,
                   profile: bool = True) -> dict[str, Any]:
    """Propose the cut-site shift decision BEFORE prepare_run.

    For Tn5 assays (ATAC / scATAC / deaminase) BAMs do not record whether
    +4/−5 was already applied. This tool returns a plan (proposed
    pre_shifted, rationale, choices) so you or the user can confirm. For those
    assays prepare_run refuses to write a run until you either pass
    pre_shifted=… or confirm_shift=True.

    DNase is different: the 5′ aligned base is already the cut, so
    ``effective_action`` is ``none`` and drivers do not re-apply ATAC +4/−5.
    Pseudo-cutsite coordinates are likewise left unshifted.

    Args:
        assay: declared assay (ATAC-seq / scATAC / DNase-seq / deaminase / …).
        bam: optional BAM or fragments path — when set and profile=True, runs a
            *light* inspect_inputs (20k reads, 90s) so fragments files get
            pre_shifted=4/-5 automatically. Full-depth inspect_inputs is separate.
        peaks: optional peaks (improves inspect cross-checks only).
        pre_shifted: if already known (0 | 4/-5 | 4/-4), the plan is confirmed.
        profile: when bam= is given, inspect the file first (default True).
            Set False to skip SSH/apptainer and plan from assay alone (fast).
    """
    alignment: dict[str, Any] = {}
    inspect_report: dict[str, Any] | None = None
    warnings: list[str] = []
    if bam and profile:
        # Full inspect_inputs samples 200k reads via apptainer over SSH and often
        # exceeds a typical MCP client deadline (~60–120s) on multi-hundred-M BAMs.
        # Use a light profile here; call inspect_inputs directly for deep checks.
        try:
            inspect_report = inspect_inputs(
                bam=bam, peaks=peaks, assay=assay, max_reads=20_000, timeout=90)
        except Exception as e:  # noqa: BLE001
            warnings.append(f"inspect_inputs raised {type(e).__name__}: {e}")
            inspect_report = {"ok": False, "error": str(e)}
        if inspect_report.get("needs_confirmation"):
            warnings.append(
                "execution workdir not confirmed — show plan_workdir() to the user, "
                "then plan_workdir(confirm_workdir=True) before profiling the BAM "
                "(or plan_cut_shift(..., profile=False) to plan from assay alone).")
        elif inspect_report.get("ok"):
            alignment = inspect_report.get("alignment") or {}
        else:
            err = (inspect_report.get("error") or "")
            warnings.append(
                "light inspect_inputs failed or timed out — planning from assay "
                f"alone. Detail: {err or 'unknown'}. Re-call with profile=False "
                "to skip, or run inspect_inputs(...) separately.")
    plan = _plan_cut_shift(assay=assay, pre_shifted=pre_shifted,
                           alignment=alignment)
    out: dict[str, Any] = {"ok": True, "shift_plan": plan}
    if warnings:
        out["warnings"] = warnings
    if inspect_report is not None:
        out["inspect"] = {
            "ok": inspect_report.get("ok"),
            "blocking": inspect_report.get("blocking"),
            "issues": inspect_report.get("issues"),
            "alignment_format": (inspect_report.get("alignment") or {}).get("format"),
            "pre_shifted_detected": (inspect_report.get("alignment") or {}).get("pre_shifted"),
            "max_reads": 20_000,
        }
    return out


@mcp.tool()
def plan_tf_scope(caller: str | None = None, cell_line: str | None = None,
                  chip_bed: str | None = None, tf_list: str | None = None,
                  max_motifs: int | None = None, scope_mode: str | None = None,
                  confirm_tf_scope: bool = False,
                  library_motif_count: int | None = None,
                  genome: str | None = None) -> dict[str, Any]:
    """Propose motif-caller TF / motif scope BEFORE prepare_run.

    Motif-informed callers (PIQ, FLR, CENTIPEDE, TOBIAS, msCentipede, …) otherwise
    default to the full JASPAR/FIMO library. This tool returns a plan the agent
    must show the user. prepare_run refuses until a scope is confirmed via:

      • scope_mode='cell_chip' with cell_line='K562'|'GM12878' (recommended), or
      • scope_mode='custom_tf_list' + tf_list=/path, or
      • scope_mode='max_motifs' + max_motifs=N (smoke), or
      • scope_mode='full_library' + confirm_tf_scope=True (expensive), or
      • confirm_tf_scope=True to accept the proposed cell_chip plan.

    Args:
        caller: registry name (optional; used in rationale).
        cell_line: e.g. K562 / GM12878 — selects curated ChIP∩FIMO TF lists.
        chip_bed: optional ChIP BED (col4 = TF) if not using the config map.
        tf_list: custom TF list file (one name per line).
        max_motifs: smoke cap (first N motifs; not cell-matched).
        scope_mode: genome_species | cell_chip | custom_tf_list | config_tf_list |
            max_motifs | full_library.
        confirm_tf_scope: accept the proposed cell_chip plan, or confirm full_library.
        library_motif_count: optional hint for full_library choice display (~1019).
        genome: hg38 | mm39 | mm10 — selects human (9606) vs mouse (10090) JASPAR lists
            when scope_mode='genome_species'.
    """
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    info = get_caller(_registry(), caller) if caller else {}
    genome_eff = explicit_genome_build(genome)
    if not genome_eff:
        return genome_clarification_needed()
    refs = (CFG.raw.get("references") or {}) if CFG.raw else {}
    tf_by_genome = {
        str(k): str(v) for k, v in (refs.get("tf_list_by_genome") or {}).items()
    }
    plan = _plan_tf_scope(
        caller=caller,
        caller_info=info,
        cell_line=cell_line,
        chip_bed=chip_bed,
        tf_list=tf_list,
        max_motifs=max_motifs,
        scope_mode=scope_mode,
        confirm_tf_scope=confirm_tf_scope,
        config_tf_list=CFG.tf_list,
        tf_list_by_cell_line=CFG.tf_list_by_cell_line,
        motif_accessions_by_cell_line=CFG.motif_accessions_by_cell_line,
        chip_bed_map=CFG.chip_bed_map,
        library_motif_count=library_motif_count or 1019,
        motif_db=CFG.motif_db_meme,
        fimo_root=_resolve_fimo_root_for_genome(CFG, genome_eff),
        genome=genome_eff,
        jaspar_metadata=CFG.jaspar_metadata,
        tf_list_by_genome=tf_by_genome,
        cfg=CFG,
    )
    return {"ok": True, "tf_scope_plan": plan,
            "next": (
                "Show tf_scope_plan.choices / rationale to the user. After they pick, "
                "call prepare_run(..., scope_mode=..., cell_line=...|tf_list=...|max_motifs=..., "
                "confirm_tf_scope=True when accepting a proposal or full_library)."
            )}


@mcp.tool()
def plan_genome_scope(caller: str | None = None, peaks: str | None = None,
                      genome_mode: str | None = None, chroms: str | None = None,
                      train_chroms: str | None = None, test_chroms: str | None = None,
                      train_cell: str | None = None,
                      millipede_mode: str | None = None,
                      confirm_genome_scope: bool = False) -> dict[str, Any]:
    """Propose genomic range (full vs partial chroms) BEFORE prepare_run.

    Every caller subsets BAM+peaks in the shared prepare_inputs step when
    ``chroms`` is set. Train/test hold-out (validation = test_chroms) is only for
    BinDNase, or MILLIPEDE when millipede_mode='supervised'. Pipeline default
    for MILLIPEDE is unsupervised — do not ask train/test then.
    Defaults: docs/confirmation_defaults.md (from config.global.toml).

    Show ``genome_plan.choices`` to the user, then confirm via prepare_run:

      • confirm_genome_scope=True          → full genome
      • chroms='chr20,chr21'               → partial (all methods)
      • genome_mode='smoke'                → chr20 (or BinDNase smoke split)
      • train_chroms=... + test_chroms=... → BinDNase / MILLIPEDE supervised only
      • genome_mode='cross_cell' + train_cell='K562'|'GM12878'
        → optional BinDNase path. Not the default. Fits on that line's provided
          ChIP-seq and scores this BAM, both across chr1–22,X.

    Args:
        caller: registry name (BinDNase always offers split; MILLIPEDE only if supervised).
        peaks: optional peaks path — used to list observed chromosomes.
        genome_mode: full_genome | chrom_list | supervised_split | smoke | cross_cell.
        chroms: comma list for partial-genome prep (all callers).
        train_chroms / test_chroms: supervised hold-out (must not overlap).
            Ignored when cross_cell is selected: both sides use chr1–22,X.
        train_cell: optional BinDNase cross_cell source, K562 or GM12878.
            Uses the provided ChIP-seq for that line. Omit it to keep the
            default hold-out on this sample.
        millipede_mode: unsupervised (catalog default) | supervised.
        confirm_genome_scope: accept full_genome (or default supervised split).
    """
    info = get_caller(_registry(), caller) if caller else {}
    plan = _plan_genome_scope(
        caller=caller,
        caller_info=info,
        peaks=peaks,
        genome_mode=genome_mode,
        chroms=chroms,
        train_chroms=train_chroms,
        test_chroms=test_chroms,
        train_cell=train_cell,
        millipede_mode=millipede_mode,
        confirm_genome_scope=confirm_genome_scope,
    )
    return {"ok": not plan.get("error"), "genome_plan": plan,
            "next": plan.get("next") or (
                "Show genome_plan.choices to the user. Then prepare_run with "
                "confirm_genome_scope=True, chroms=..., or train_chroms/test_chroms "
                "(supervised only)."
            )}


@mcp.tool()
def plan_peaks_source(caller: str | None = None, bam: str | None = None,
                      peaks: str | None = None, peaks_source: str | None = None,
                      assay: str | None = None, out_name: str | None = None,
                      genome: str | None = None, genome_size: str | None = None,
                      confirm_peaks_source: bool = False) -> dict[str, Any]:
    """Propose which peak file this assay should use.

    Match the dataset, then pass that file as peaks=:
    K562_DNase ENCFF274YGF; GM12878_DNase ENCFF759OLD;
    K562_ATAC ENCFF855PCP; GM12878_ATAC ENCFF346CZA;
    naked DNase ENCFF274YGF; naked ATAC ENCFF855PCP.
    K562_scATAC_1, GM12878_scATAC, and BMMC scATAC use MACS2 peaks.narrowPeak
    on pseudo_bulk.paired.bam — not ENCFF855PCP / ENCFF346CZA, which are the
    bulk ATAC files. Deaminase / ACCESS-ATAC uses MACS2 on the deaminase BAM
    and has no template peak file.

    Show peaks_plan.choices. Deaminase ACCESS-ATAC: prefer user peaks, else
    peaks_source=internal (omit peaks=, driver MACS2). Optional peaks_source=macs2
    runs external run_peak_calling first — pass genome= so MACS2 -g is known
    before peak calling.
    """
    assessment = None
    if peaks_path_provided(peaks):
        assessment = _probe_peaks_assessment(peaks)
    plan = _plan_peaks_source(
        stage="footprint_caller",
        caller=caller,
        peaks=peaks,
        peaks_source=peaks_source,
        confirm_peaks_source=confirm_peaks_source,
        bam=bam,
        assay=assay,
        out_name=out_name,
        genome=genome,
        genome_size=genome_size,
        peaks_assessment=assessment,
    )
    return {"ok": not plan.get("needs_confirmation") and not plan.get("needs_peaks_prep"),
            "peaks_plan": plan, "next": plan.get("next")}


@mcp.tool()
def plan_access_bias(
    caller: str | None = "ACCESS-ATAC",
    naked_bam: str | None = None,
    bias_source: str | None = None,
    confirm_bias_strategy: bool = False,
) -> dict[str, Any]:
    """Propose k-mer bias correction for ACCESS-ATAC (pipeline deaminase: skip by default).

    Ask whether enzyme-matched naked DNA BAM is available. Without it, confirm
    bias_source=skip — do not run uniform k-mer fallback. prepare_run requires
    confirm_bias_strategy=True.
    """
    plan = _plan_access_bias(
        stage="footprint_caller",
        caller=caller,
        naked_bam=naked_bam,
        bias_source=bias_source,
        confirm_bias_strategy=confirm_bias_strategy,
    )
    return {
        "ok": plan.get("confirmed") is True and not plan.get("error"),
        "bias_plan": plan,
        "next": plan.get("next"),
    }


@mcp.tool()
def plan_method_config(caller: str, method_config: dict[str, str] | None = None,
                       confirm_method_config: bool = False,
                       assay: str | None = None,
                       depth: str | None = None,
                       n_reads: float | None = None,
                       n_fragments: float | None = None,
                       n_barcodes: float | None = None,
                       has_chip: bool = False,
                       genome: str | None = None) -> dict[str, Any]:
    """Select this caller's settings for the assay and library size.

    Values come from the in-repo table. Pass the same assay and counts used
    for recommend_caller (n_reads, n_fragments, or scATAC n_barcodes). Do not
    read external benchmark trees. Show ``parameters`` and ``choices``, then
    prepare_run with confirm_method_config=True. Pass method_config only for
    keys the user edits. User edits replace a situation pick.
    """
    plan = _plan_method_config(
        caller, method_config, confirmed=confirm_method_config,
        assay=assay, depth=depth, n_reads=n_reads, n_fragments=n_fragments,
        n_barcodes=n_barcodes, has_chip=has_chip)
    from .runs import placeholders_in

    caller_info = get_caller(_registry(), caller)
    used_ph = placeholders_in(caller_info)
    if plan.get("ok") and "rgtdata" in used_ph:
        from .genome_refs import explicit_genome_build, resolve_genome_build
        from .readiness import _hint_rgtdata_probe_rows

        build = explicit_genome_build(genome)
        if not build:
            plan["hint_rgtdata"] = {
                "ok": False,
                "needs_clarification": True,
                "missing": ["genome"],
                "error": "genome is required before a RGT-HINT reference check",
            }
            plan["needs_clarification"] = True
            plan["missing"] = ["genome"]
            probe = []
        else:
            _resolved, _, _ = resolve_genome_build(CFG, build)
            build = _resolved
            probe = [p for _, p in _hint_rgtdata_probe_rows(CFG, build) if p.startswith("/")]
        if not build:
            hint_env = plan["hint_rgtdata"]
        else:
            present = _exec_exists_map(probe) if probe else {}
            hint_env = _assess_hint_rgtdata(CFG, build, present=present)
        if build:
            plan["hint_rgtdata"] = hint_env
        if build and not hint_env.get("ok"):
            extra = (
                " Configure RGT-HINT reference data first: call ensure_hint_rgtdata("
                f"out_name='hint_rgtdata', organism={build!r}, fetch_genome=True) on a networked host, "
                "then check_run_readiness(caller='RGT-HINT', ...)."
            )
            plan["next"] = (plan.get("next") or "").rstrip() + extra
    if plan.get("ok") and "scprinter_data" in used_ph:
        from .readiness import _scprinter_cache_probe_rows

        probe = [p for _, p in _scprinter_cache_probe_rows(CFG) if p.startswith("/")]
        present = _exec_exists_map(probe) if probe else {}
        sc_env = _assess_scprinter_cache(CFG, present=present)
        plan["scprinter_cache"] = sc_env
        if not sc_env.get("ok"):
            extra = (
                " Configure scPrinter cache first: call bootstrap_scprinter_offline_cache("
                "cache=..., submit=True) for a cold start, or ensure_scprinter_cache("
                "fetch=True) for a six-file top-up only — on a networked host "
                "(requires references.genome_fasta), then check_run_readiness("
                f"caller={plan.get('caller')!r}, ...)."
            )
            plan["next"] = (plan.get("next") or "").rstrip() + extra
    ready = bool(plan.get("ok")) and not plan.get("needs_confirmation")
    if plan.get("hint_rgtdata") and not plan["hint_rgtdata"].get("ok"):
        ready = False
    if plan.get("scprinter_cache") and not plan["scprinter_cache"].get("ok"):
        ready = False
    out = {"ok": ready, "method_config_plan": plan, "next": plan.get("next")}
    if plan.get("needs_clarification"):
        out["needs_clarification"] = True
        out["missing"] = list(plan.get("missing") or ["genome"])
    return out


def _hpc_registry_tool(tool: str, arguments: dict[str, Any], *, timeout: int = 120) -> dict[str, Any]:
    """Forward one yeti-hpc-slurm registry tool. No local SSH fallback."""
    from .execution_probe import (
        deny_live_remote_reason,
        host_side_effect_tool,
        live_remote_allowed,
    )
    from .hpc_client import HpcUnavailable, get_client

    # Registry list/register/inspect may use a local stdio child. Host-side
    # tools (SSH, rsync, sbatch, cancel) stay fail-closed under isolation.
    if host_side_effect_tool(tool) and not live_remote_allowed():
        return {
            "ok": False,
            "error": deny_live_remote_reason() or "live remote HPC tool denied",
            "tool": tool,
        }
    try:
        payload = get_client().call_tool(tool, arguments, timeout=timeout)
    except HpcUnavailable as exc:
        return {"ok": False, "error": str(exc)}
    if isinstance(payload, dict):
        return payload
    return {"ok": False, "error": "yeti-hpc-slurm returned a non-object response"}


def _stamp_execution(payload: dict[str, Any]) -> dict[str, Any]:
    """Attach the settings the caller must pass on the next tool call."""
    from .execution_session import export_execution_spec

    payload["execution"] = export_execution_spec(CFG)
    return payload


def _loaded_execution_snapshot() -> dict[str, Any]:
    return {
        "mode": CFG.execution.mode,
        "ssh_host": CFG.execution.ssh_host,
        "executor_id": remote_executor_id(CFG.execution),
        "scheduler": CFG.execution.scheduler,
        "partition": CFG.execution.slurm.partition,
        "container_runtime": CFG.execution.container_runtime,
        "runs_root": CFG.runs_root,
    }


def _with_saved_execution(spec: dict[str, Any]) -> dict[str, Any]:
    """Fill a missing SSH host from this checkout. Do not copy a work directory or partition."""
    from .execution_session import read_saved_session

    saved = read_saved_session()
    if not saved:
        return spec
    out = dict(spec)
    host = str(saved.get("ssh_host") or "").strip()
    if host and not str(out.get("ssh_host") or "").strip():
        out["ssh_host"] = host
    return out


def _apply_registered_executor(registered: dict[str, Any]) -> dict[str, Any]:
    """Return this call's executor settings without writing the process config."""
    from .execution_session import bind_registered_executor, export_execution_spec

    shadow = copy.deepcopy(CFG)
    try:
        notes = bind_registered_executor(shadow, registered)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    spec = export_execution_spec(shadow)
    loaded = {
        "mode": shadow.execution.mode,
        "executor_id": spec.get("executor_id") or "",
        "ssh_host": shadow.execution.ssh_host,
        "scheduler": shadow.execution.scheduler,
        "partition": shadow.execution.slurm.partition,
        "container_runtime": shadow.execution.container_runtime,
        "config_path": getattr(shadow, "config_path", ""),
        "runs_root": shadow.runs_root,
    }
    return {
        "ok": True,
        "footprint_note": " ".join(notes),
        "loaded_execution": loaded,
        "execution": spec,
    }


def _normalize_execution_where(where: str) -> tuple[str, bool]:
    text = str(where or "").strip()
    lowered = text.lower()
    if lowered in {"local", "laptop", "mac", "here"}:
        return "local", True
    return text, False


def _execution_host_summary(
    *,
    local: bool,
    where: str,
    loaded: dict[str, Any],
    probe_ok: bool | None,
    supplied_work_dir: str = "",
    supplied_partition: str = "",
) -> str:
    if local:
        root = supplied_work_dir.strip()
        if root:
            return (
                f"Selected this machine (work directory {root}). "
                "The user can say they confirm the work directory to continue."
            )
        return (
            "Selected this machine. The work directory was not given in this call. "
            "Ask the user for an absolute path on this machine. "
            "Do not take one from a saved session or from the config."
        )
    host = where
    sched = loaded.get("scheduler") or ""
    conn = "Connectivity check passed." if probe_ok else (
        "Host is registered. Ask to check the cluster if SSH should be verified." if probe_ok is None else "Connectivity check failed; see error."
    )
    root = supplied_work_dir.strip()
    part = supplied_partition.strip()
    if root and part:
        return (
            f"Switched to cluster {host} ({sched or 'ssh'}, partition {part}, work directory {root}). {conn} "
            "The user can confirm the work directory, then start setup."
        )
    missing = []
    if not part:
        missing.append("Slurm partition")
    if not root:
        missing.append("absolute work directory")
    return (
        f"Bound cluster {host} ({sched or 'ssh'}). {conn} "
        f"This call did not include the {' or the '.join(missing)}. "
        "Ask the user. A value from another conversation is not reused, and neither value is written to the executor registry."
    )


@mcp.tool()
def use_execution_host(
    where: str = "",
    work_dir: str = "",
    partition: str = "",
    list_only: bool = False,
) -> dict[str, Any]:
    """Pick where runs execute — one call for conversational use.

    The user only names the host (``local``, ``hpc.example.invalid``, an SSH config
    ``Host``, etc.) and optionally a remote ``work_dir`` and Slurm ``partition``.
    This registers the host for this call. It does not open SSH: connectivity is
    a later read-only check (``check the cluster`` / ``connect_runtime_host``).
    The returned ``execution`` object is not stored. Pass it as ``execution``
    on every later tool call, together with that call's ``request_plan``.
    An omitted ``work_dir`` or ``partition`` is not taken from an earlier call.
    Do **not** expose ``register_runtime_executor`` arguments in chat.

    ``list_only=True`` lists executors from the shared registry (no SSH) — the
    former ``list_runtime_executors`` entry point.
    """
    if list_only or not str(where or "").strip():
        if list_only:
            return _hpc_registry_tool("list_executors", {})
        return {"ok": False, "error": "where is required (this machine or a cluster host)"}
    target, is_local = _normalize_execution_where(where)
    if not target:
        return {"ok": False, "error": "where is required (this machine or a cluster host)"}
    from .execution_session import relocate_runs_root
    from .request_plan import stamp_user_inputs

    wd = str(work_dir or "").strip()
    part = str(partition or "").strip()
    stamp_user_inputs(
        execution_host=where,
        **({"runs_root": wd} if wd else {}),
        **({"partition": part} if part else {}),
    )
    caps = None if is_local else ["bash", "slurm", "apptainer"]
    sched = "none" if is_local else "slurm"
    # The registry records how to reach the host. Partition and work directory
    # belong to this call's returned execution object, not to the process.
    # Connectivity is a separate read-only check (``check the cluster`` /
    # ``connect_runtime_host`` / ``test_executor``). A failed probe must not
    # undo registration or leave this call without an execution object.
    out = register_runtime_executor(
        target=target,
        executor_id="local" if is_local else "hpc",
        scheduler=sched,
        partition="",
        work_dir="",
        capabilities=caps,
        make_default=True,
        probe=False,
    )
    if not out.get("ok"):
        loaded = dict(out.get("loaded_execution") or _loaded_execution_snapshot())
    else:
        loaded = dict(out.get("loaded_execution") or _loaded_execution_snapshot())
        if wd:
            loaded["runs_root"] = wd
        if part:
            loaded["partition"] = part
    missing: list[str] = []
    if not wd:
        missing.append("work_dir")
        loaded["runs_root"] = ""
    if not is_local and not part:
        missing.append("partition")
        loaded["partition"] = ""
    if missing:
        out["needs_input"] = missing
        out["loaded_execution"] = loaded
        recorded = out.get("executor")
        if isinstance(recorded, dict):
            if "work_dir" in missing:
                recorded["work_dir"] = ""
            if "partition" in missing:
                recorded["partition"] = ""
        out["footprint_note"] = (
            f"This call did not include {', '.join(missing)}. "
            "Ask the user. Those values were not taken from a saved session "
            "and were not written to the executor registry."
        )
    elif out.get("loaded_execution"):
        out["loaded_execution"] = loaded
    if not out.get("ok"):
        out["summary"] = f"Could not switch to {where}: {out.get('error') or 'see details'}"
        return out
    probe = out.get("probe") if isinstance(out.get("probe"), dict) else None
    probe_ok = bool(probe.get("ok")) if probe else (True if is_local else None)
    out["summary"] = _execution_host_summary(
        local=is_local,
        where=where,
        loaded=loaded,
        probe_ok=probe_ok,
        supplied_work_dir=wd,
        supplied_partition=part,
    )
    out["user_phrases"] = {
        "confirm_workdir": "confirm the work directory",
        "start_setup": "start setup",
        "check_cluster": "check the cluster",
    }
    registered_execution = dict(out.get("execution") or {})
    stamped = _stamp_execution(out)
    execution = dict(registered_execution)
    if wd:
        execution["work_dir"] = wd
        execution["runs_root"] = wd
    if part:
        execution["partition"] = part
    if execution:
        stamped["execution"] = execution
    stamped["loaded_execution"] = loaded
    return stamped


def list_runtime_executors() -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``use_execution_host(list_only=True)``."""
    return _hpc_registry_tool("list_executors", {})


@mcp.tool()
def register_runtime_executor(
    target: str,
    executor_id: str | None = None,
    scheduler: str | None = None,
    partition: str = "",
    work_dir: str = "",
    label: str = "",
    ssh_user: str = "",
    ssh_port: int | None = None,
    capabilities: list[str] | None = None,
    make_default: bool = False,
    probe: bool = False,
) -> dict[str, Any]:
    """Declare where work runs for this session (execution-target step).

    Forwards to yeti-hpc-slurm ``register_executor``. Use ``target`` ``local`` /
    ``local`` for this machine, or an SSH config ``Host`` / hostname / IP the user
    names (for example a cluster login alias). Keys stay in ``~/.ssh/config``.
    Call before ``plan_workdir`` when the user picks a host. ``partition`` is
    required for Slurm clusters. A successful registration applies that
    executor to this call and, when ``work_dir`` is set, to that directory.
    Pass the returned ``execution`` object on later calls. It is not kept.
    """
    args: dict[str, Any] = {
        "target": target,
        "make_default": make_default,
        "probe": probe,
    }
    if executor_id is not None:
        args["executor_id"] = executor_id
    if scheduler is not None:
        args["scheduler"] = scheduler
    if partition:
        args["partition"] = partition
    if work_dir:
        args["work_dir"] = work_dir
    if label:
        args["label"] = label
    if ssh_user:
        args["ssh_user"] = ssh_user
    if ssh_port is not None:
        args["ssh_port"] = ssh_port
    if capabilities:
        args["capabilities"] = capabilities
    timeout = 90 if not probe else 180
    result = _hpc_registry_tool("register_executor", args, timeout=timeout)
    if not result.get("ok"):
        return result
    applied = _apply_registered_executor(result)
    if not applied.get("ok"):
        return {**result, **applied, "ok": False}
    result.update(applied)
    result["questionnaire_step"] = "execution_target"
    result["next_workdir"] = (
        "Show the work directory inside the complete plan. One agreement covers "
        "creating directories, pulling images, installing the environment, "
        "reference and other downloads, and submitting the job. Pass "
        "confirm_workdir=True from that agreement. Do not ask those separately."
    )
    _attach_planned_bars(result, current_request_plan())
    return result


def apply_runtime_executor(executor_id: str | None = None) -> dict[str, Any]:
    """Apply a registry executor to this call without re-registering.

    Compatibility helper (not MCP-registered). Prefer
    ``connect_runtime_host(apply_only=True)`` after MCP reload when the registry
    still lists the cluster.
    """
    eid = str(executor_id or "").strip()
    if not eid:
        listed = _hpc_registry_tool("list_executors", {})
        if not listed.get("ok"):
            return listed
        eid = str(listed.get("default_executor") or "").strip()
        if not eid:
            return {
                "ok": False,
                "error": "no default executor; call register_runtime_executor first",
            }
    inspected = _hpc_registry_tool("inspect_executor", {"executor_id": eid}, timeout=60)
    if not inspected.get("ok"):
        return inspected
    spec = inspected.get("executor")
    if not isinstance(spec, dict):
        return {"ok": False, "error": f"inspect_executor returned no body for {eid}"}
    spec = _with_saved_execution(spec)
    applied = _apply_registered_executor({"executor_id": eid, "executor": spec})
    if not applied.get("ok"):
        return applied
    out = {
        "ok": True,
        "executor_id": eid,
        **applied,
        "questionnaire_step": "execution_target",
        "next_workdir": (
            "Show the work directory inside the complete plan. One agreement covers "
            "directory creation, image pulls, environment installation, reference "
            "and other downloads, and job submission. Pass confirm_workdir=True "
            "from that agreement. Do not ask those separately."
        ),
    }
    _attach_planned_bars(out, current_request_plan())
    return out


@mcp.tool()
def connect_runtime_host(
    executor_id: str | None = None,
    apply_session: bool = True,
    apply_only: bool = False,
) -> dict[str, Any]:
    """Probe one registered executor (SSH connectivity and Slurm when configured).

    Forwards to yeti-hpc-slurm ``connect_hpc``. When ``apply_session`` is true
    (default), also applies that executor to this call. Pass the returned
    ``execution`` object on later ``plan_workdir`` / ``submit_job`` calls.

    ``apply_only=True`` skips the SSH probe and only applies a registry executor
    (former ``apply_runtime_executor``).
    """
    if apply_only:
        return apply_runtime_executor(executor_id=executor_id)
    args: dict[str, Any] = {}
    if executor_id:
        args["executor_id"] = executor_id
    result = _hpc_registry_tool("connect_hpc", args, timeout=120)
    if not result.get("ok") or not apply_session:
        return result
    eid = str(result.get("executor_id") or executor_id or "").strip()
    if not eid:
        listed = _hpc_registry_tool("list_executors", {})
        eid = str(listed.get("default_executor") or "").strip()
    if not eid:
        result["session_apply"] = {
            "ok": False,
            "error": "connect ok but no executor_id to apply",
        }
        return result
    inspected = _hpc_registry_tool("inspect_executor", {"executor_id": eid}, timeout=60)
    if not inspected.get("ok"):
        result["session_apply"] = inspected
        return result
    spec = inspected.get("executor")
    if not isinstance(spec, dict):
        result["session_apply"] = {"ok": False, "error": "missing executor spec"}
        return result
    spec = _with_saved_execution(spec)
    applied = _apply_registered_executor({"executor_id": eid, "executor": spec})
    result["session_apply"] = applied
    if applied.get("ok"):
        result["loaded_execution"] = applied.get("loaded_execution")
        result["footprint_note"] = applied.get("footprint_note")
    return result


@mcp.tool()
def runtime_identity() -> dict[str, Any]:
    """Read-only identity of this MCP process and whether executing code changed.

    Hashes recorded at import are the bytes this process loaded. A different
    hash on disk means the file changed after startup; it does not mean Python
    reloaded that module. Git HEAD, branch, and worktree status are diagnostic
    and do not by themselves mark the process inconsistent. The environment is
    not returned.
    """
    from .execution_session import restore_execution_session
    from .runtime_identity import runtime_identity as _identity

    restore_execution_session(CFG)
    info = _identity()
    info["loaded_execution"] = {
        "mode": CFG.execution.mode,
        "executor_id": remote_executor_id(CFG.execution) if CFG.execution.mode == "ssh" else "",
        "ssh_host": CFG.execution.ssh_host,
        "scheduler": CFG.execution.scheduler,
        "container_runtime": CFG.execution.container_runtime,
        "config_path": getattr(CFG, "config_path", ""),
        "runs_root": CFG.runs_root,
    }
    return info


@mcp.tool()
def plan_workdir(
    confirm_workdir: bool = False,
    confirm_create_dirs: bool = False,
    revoke_workdir: bool = False,
    directory: str | None = None,
) -> dict[str, Any]:
    """Show execution workspace paths and whether the user has confirmed them.

    All run outputs, reference cache, benchmark downloads, and staged drivers
    resolve under ``paths.runs_root`` (override at server start:
    ``FOOTPRINT_MCP_RUNS_ROOT``).     Bootstrap dirs (containers, Apptainer cache/tmp) go under ``{runs_root}/_workspace/``.
    Pull images only via ``pull_container_images`` — MCP does not write pull shell scripts.
    Call this **before** the first
    ``prepare_run``, ``fetch_benchmark_data``, or ``benchmark_caller`` on a
    new workspace.

    Step 1: show paths (default). Pass ``directory`` when the user has named an
    absolute path on the execution host (the same path given to
    ``register_runtime_executor`` as ``work_dir``). If ``needs_input`` is true,
    the work directory is still missing: ask the user for an absolute path and
    wait. Do not invent a path or reuse another machine's directory.
    Step 2: the absolute path is a fact. Creating the directory is not a
    separate question. The one plan agreement covers directory creation,
    image pulls, environment installation, reference and other downloads, and
    job submission. Pass ``confirm_workdir=True`` and ``confirm_create_dirs=True``
    from that agreement. Do not ask them separately. The absolute path is
    written into this conversation's config file at ``{runs_root}/config``
    on the execution host (or ``YETI_HOST_CONFIG_DIR``). It is not written
    into the checkout or into ``/tmp``. Pass ``execution`` from this response, and
    ``request_plan`` with ``workdir_confirmed``, on later calls. Neither is kept
    after this call. ``confirm_create_dirs=True`` creates ``_workspace/*`` on the
    execution host. ``revoke_workdir=True`` drops the grant for this identity.
    Per-run ``runs/units/{out_name}/`` dirs are created only on
    ``prepare_run`` with ``confirm_create_dirs=True`` from that same agreement.
    """
    from .execution_session import restore_execution_session

    restore_execution_session(CFG)
    if revoke_workdir:
        revoke_workdir_grant(CFG)
    from .execution_session import relocate_runs_root, user_named_root

    named = user_named_root(str(CFG.runs_root or ""))
    if directory and str(directory).strip():
        try:
            relocate_runs_root(CFG, str(directory).strip())
        except ValueError as exc:
            return _stamp_execution({"ok": False, "needs_input": True, "error": str(exc)})
        named = True
    saved_config = ""
    if (directory and str(directory).strip()) or confirm_workdir:
        root = str(CFG.runs_root or "")
        if root.startswith("/"):
            from .config import ConfigLoadError, record_conversation_workdir

            try:
                saved_config = str(record_conversation_workdir(CFG, root))
            except (ConfigLoadError, OSError) as exc:
                return _stamp_execution({"ok": False, "needs_input": True, "error": str(exc)})
    exists = _runs_root_on_host(str(CFG.runs_root or ""))
    if confirm_workdir:
        blocked_confirm = _workdir_gate(CFG, confirm=True, skip=False, stage="plan_workdir")
        if blocked_confirm:
            plan = _plan_workdir(CFG, directory_exists=exists, user_named=named)
            if saved_config:
                plan["conversation_config"] = saved_config
            merged = {**plan, **blocked_confirm}
            merged["ok"] = False
            merged["confirmed"] = False
            merged["needs_confirmation"] = True
            _attach_planned_bars(merged, current_request_plan())
            return _stamp_execution(merged)
    plan = _plan_workdir(CFG, directory_exists=exists, user_named=named)
    if saved_config:
        plan["conversation_config"] = saved_config
    blocked = _workdir_gate(CFG, confirm=False, skip=False, stage="plan_workdir")
    if blocked and not confirm_workdir:
        merged = {**plan, **blocked}
        _attach_planned_bars(merged, current_request_plan())
        return _stamp_execution(merged)
    if confirm_create_dirs and plan.get("ok"):
        ex = _executor()
        touch = touch_workspace_dirs(
            CFG, ex, confirm_create_dirs=True, stage="plan_workdir",
        )
        if touch:
            merged = {**plan, **touch}
            _attach_planned_bars(merged, current_request_plan())
            return _stamp_execution(merged)
        plan["workspace_init"] = {"ok": True, "created": True}
        plan["needs_create_confirmation"] = False
        plan["workspace_create_confirmed"] = True
    if confirm_workdir and _workdir_is_confirmed(CFG):
        plan["workdir_confirmed"] = True
    if (
        str(CFG.runs_root or "").startswith("/")
        and (plan.get("workdir_confirmed") or plan.get("workspace_create_confirmed"))
    ):
        from .setup_progress import record_setup_confirmation

        record_setup_confirmation(
            CFG,
            _executor(),
            workdir=bool(plan.get("workdir_confirmed")),
            workspace_create=bool(plan.get("workspace_create_confirmed")),
        )
    _attach_planned_bars(plan, current_request_plan())
    return _stamp_execution(plan)


@mcp.tool()
def read_workspace_snapshot(
    out_name: str | None = None,
    run_dir: str | None = None,
    local_path: str | None = None,
) -> dict[str, Any]:
    """Load a per-run ``workspace_snapshot.json`` for manual resume (no auto-apply).

    Provide ``out_name`` (resolves under ``runs/units/``), ``run_dir``, or a
    ``local_path`` on the machine running MCP. Returns saved env, Q tables,
    and ``resume.next`` instructions — set env yourself before restarting MCP.
    """
    from .workspace_binding import (
        read_workspace_snapshot_file,
        read_workspace_snapshot_remote,
        resume_instructions,
        snapshot_path_for_run,
    )

    payload: dict[str, Any] | None = None
    resolved_run_dir = str(run_dir or "").strip()
    if local_path:
        payload = read_workspace_snapshot_file(Path(local_path).expanduser())
        if payload and not resolved_run_dir:
            resolved_run_dir = str(payload.get("run_dir") or "").strip()
    elif resolved_run_dir:
        payload = read_workspace_snapshot_remote(_executor(), resolved_run_dir)
    elif out_name:
        resolved_run_dir = _run_dir(out_name.strip())
        payload = read_workspace_snapshot_remote(_executor(), resolved_run_dir)
    else:
        return {
            "ok": False,
            "error": "provide out_name, run_dir, or local_path",
        }
    if payload is None:
        return {
            "ok": False,
            "error": "snapshot not found or unreadable",
            "path": snapshot_path_for_run(resolved_run_dir) if resolved_run_dir else local_path,
        }
    return {
        "ok": True,
        "path": snapshot_path_for_run(resolved_run_dir) if resolved_run_dir else local_path,
        "snapshot": payload,
        "resume": resume_instructions(payload),
    }


def _harmonize_interval_inputs(
    run_dir: str,
    inputs: dict[str, str],
    *,
    caller: str | None = None,
    genome: str | None = None,
) -> dict[str, Any]:
    """Adapt BED, BEDPE, or fragments onto the selected reference before a command is built."""
    from .chromosome_gate import harmonize_execution_inputs

    try:
        from .task_continuation import bound_task_id
        task = bound_task_id() or caller or "task"
    except Exception:
        task = caller or "task"
    return harmonize_execution_inputs(
        _executor(),
        work_dir=str(Path(run_dir).resolve()) if run_dir else str(Path.cwd()),
        genome=genome,
        inputs=inputs,
        caller=caller,
        task_id=str(task),
        fasta=getattr(CFG, "genome_fasta", None),
        chrom_sizes=getattr(CFG, "chrom_sizes", None),
    )


def _adapt_prepare_peaks(
    *,
    run_dir: str,
    peaks: str | None,
    genome: str | None,
    fasta: str | None,
    chrom_sizes: str | None,
    caller: str | None,
    pre_inspection: dict[str, Any] | None,
) -> dict[str, Any]:
    """Adapt a local peaks file to the selected reference. Remote files stay for the executor gate."""
    from drivers._lib.chromosome_compatibility import read_chrom_sizes, read_fasta_fai
    from drivers._lib.chromosome_format_adapter import adapt_chromosome_inputs

    catalog: dict[str, int] = {}
    identity = ""
    fasta_text = str(fasta or "")
    sizes_text = str(chrom_sizes or "")
    if fasta_text and Path(fasta_text + ".fai").is_file():
        catalog = read_fasta_fai(fasta_text)
        identity = fasta_text + ".fai"
    elif fasta_text.endswith(".fai") and Path(fasta_text).is_file():
        catalog = read_fasta_fai(fasta_text)
        identity = fasta_text
    elif sizes_text and Path(sizes_text).is_file():
        catalog = read_chrom_sizes(sizes_text)
        identity = sizes_text
    if not catalog or not peaks or not Path(str(peaks)).is_file():
        executor = _executor()
        if peaks and getattr(getattr(executor, "cfg", None), "mode", "") == "ssh":
            from .chromosome_gate import harmonize_execution_inputs

            return harmonize_execution_inputs(
                executor,
                work_dir=str(Path(run_dir).resolve()),
                genome=genome,
                inputs={"peaks": str(peaks)},
                caller=caller,
                task_id=str(getattr(CFG.execution, "executor_id", "") or "prepare"),
                fasta=fasta,
                chrom_sizes=chrom_sizes,
                pre_inspection=pre_inspection,
            )
        return {
            "status": "unchanged",
            "reason": "reference catalog or peaks are not on this host",
            "outputs": {},
        }
    try:
        from .task_continuation import bound_task_id
        task = bound_task_id() or "prepare"
    except Exception:
        task = "prepare"
    executor_id = str(getattr(CFG.execution, "executor_id", "") or "local")
    return adapt_chromosome_inputs(
        task_id=str(task),
        executor_id=executor_id,
        reference_identity=identity,
        catalog=catalog,
        genome=genome,
        inputs={"peaks": str(peaks)},
        caller=caller,
        caller_naming="reference",
        work_dir=str(Path(run_dir).resolve()),
        pre_inspection=pre_inspection,
    )


@mcp.tool()
@command_preview("caller")
def prepare_run(caller: str, bam: str, out_name: str, peaks: str | None = None,
                assay: str | None = None, motif_db: str | None = None,
                chip_bed: str | None = None, tf: str | None = None,
                pre_shifted: str | None = None,
                confirm_shift: bool = False,
                skip_shift_check: bool = False,
                peaks_source: str | None = None,
                confirm_peaks_source: bool = False,
                skip_peaks_check: bool = False,
                macs_peaks_out_name: str | None = None,
                cell_line: str | None = None,
                tf_list: str | None = None,
                max_motifs: int | None = None,
                scope_mode: str | None = None,
                confirm_tf_scope: bool = False,
                skip_tf_scope_check: bool = False,
                genome_mode: str | None = None,
                chroms: str | None = None,
                train_chroms: str | None = None,
                test_chroms: str | None = None,
                train_cell: str | None = None,
                millipede_mode: str | None = None,
                confirm_genome_scope: bool = False,
                skip_genome_scope_check: bool = False,
                method_config: dict[str, str] | None = None,
                confirm_method_config: bool = False,
                skip_method_config_check: bool = False,
                skip_hint_env_check: bool = False,
                skip_scprinter_env_check: bool = False,
                confirm_workdir: bool = False,
                confirm_create_dirs: bool = False,
                skip_workdir_check: bool = False,
                depth: str | None = None,
                n_reads: float | None = None,
                n_fragments: float | None = None,
                n_barcodes: float | None = None,
                n_cut_sites: float | None = None,
                genome: str | None = None,
                input_profile: dict | None = None,
                naked_bam: str | None = None,
                bias_source: str | None = None,
                confirm_bias_strategy: bool = False,
                extra: dict[str, str] | None = None) -> dict[str, Any]:
    """Prepare (but do not submit) a footprint-calling run on the user's data.

    Renders the caller's container command template into a run directory on the
    execution host and returns a preview. After the user has confirmed one plan,
    phase execution is ``run_autonomous_workflow``. Do not call this tool to
    start, retry, or switch a phase of that plan.

    Peak files are assay-specific. Do not reuse a bulk ATAC accession on
    another assay. ``K562_DNase`` uses ``ENCFF274YGF``; ``GM12878_DNase`` uses
    ``ENCFF759OLD``; ``K562_ATAC`` uses ``ENCFF855PCP``; ``GM12878_ATAC`` uses
    ``ENCFF346CZA``. Naked DNase (``SRR1565781``, ``SRR1565782``) uses
    ``ENCFF274YGF``. Naked ATAC (``SRR072187``) uses ``ENCFF855PCP``.
    ``K562_scATAC_1``, ``GM12878_scATAC``, and BMMC use MACS2
    ``peaks.narrowPeak`` on that sample's ``pseudo_bulk.paired.bam``. The bulk
    ATAC accessions on those scATAC templates are rejected until the user
    confirms ``peaks_source=supply``. ACCESS-ATAC on ``K562_deaminase`` or
    ``GM12878_deaminase`` uses the original sample and internal MACS2
    (omit ``peaks=``, ``peaks_source=internal``). Every other deaminase caller
    uses the expanded pseudocutsite sample. Do not point ACCESS-ATAC at the
    expanded unit, and do not drop ACCESS-ATAC because that unit has no
    ACCESS-ATAC BED.

    Workdir gate
    ------------
    Refuses until the user confirms ``paths.runs_root`` and derived paths
    (reference cache, benchmark_data_dir, drivers_dir). Call ``plan_workdir()``
    first, show ``workdir_plan.workdir`` to the user, then pass
    ``confirm_workdir=True`` after the user agrees. ``skip_*`` does not turn a
    question off. Questions stay on until the user says they do not need one
    and you call ``confirmation_policy(waive=[...])`` (then pass ``waived_gates``).

    Cut-site shift gate (Tn5 assays)
    --------------------------------
    Nothing in a BAM records an upstream +4/−5 correction. For ATAC / scATAC /
    deaminase, this tool REFUSES to write the run until the shift decision is
    confirmed:

      • pass pre_shifted='0' | '4/-5' | '4/-4'  (preferred — explicit), or
      • pass confirm_shift=True to accept the proposed default, or
      • call plan_cut_shift(...) first, then re-call with your choice.

    DNase, and a pseudocutsite-adapted BAM, skip the gate (no Tn5 shift). skip_shift_check=True
    bypasses the gate entirely (not recommended).

    Motif / TF scope gate (motif-informed callers)
    ---------------------------------------------
    PIQ / FLR / CENTIPEDE / TOBIAS / msCentipede must not silently run the full
    library. Call plan_tf_scope first, show the user the choices, then confirm:

      • scope_mode='cell_chip' + cell_line='K562'|'GM12878' (recommended), or
      • scope_mode='custom_tf_list' + tf_list=/path, or
      • max_motifs=N (smoke), or
      • scope_mode='full_library' + confirm_tf_scope=True.

    Genomic range gate (all callers)
    --------------------------------
    Call plan_genome_scope first. prepare_run refuses until confirmed:

      • confirm_genome_scope=True (full genome), or
      • chroms='chr20,chr21' (partial — prep subsets BAM+peaks for every method), or
      • genome_mode='smoke', or
      • train_chroms + test_chroms for BinDNase, or MILLIPEDE when
        millipede_mode='supervised' (catalog default unsupervised — no train/test ask).

    Peaks gate (callers that require peaks)
    ---------------------------------------
    If peaks= is omitted, prepare_run refuses until the user chooses:

      • peaks_source='supply' + peaks=/path + confirm_peaks_source=True, or
      • peaks_source='internal' + confirm_peaks_source=True (ACCESS-ATAC: omit peaks=,
        internal MACS2 — benchmark default), or
      • peaks_source='macs2' + confirm_peaks_source=True → optional run_peak_calling,
        then re-call prepare_run with peaks=.../peaks.narrowPeak.

    ACCESS bias gate (ACCESS-ATAC only)
    -----------------------------------
    Call plan_access_bias first. prepare_run refuses until confirm_bias_strategy=True:
      • bias_source='skip' (deaminase benchmark — no uniform k-mer fallback), or
      • bias_source='naked' + naked_bam=/path for enzyme-matched naked DNA.

    Job size
    --------
    The floor is 4 CPU, 32G, and 3 days. Library size is read from the BAM
    index or the fragments file. Depth and read counts are not required.
    Memory and wall time rise from the recorded catalog for this caller and
    that measured library, with slack. External Slurm templates are not copied.

    Args:
        caller: registry caller name (see list_callers).
        bam: absolute path to the input BAM on the execution host. On a demo
            plan, an omitted bam, peaks, index, and the published processing
            fields are the declared demo preset.
        out_name: run directory name under runs_root (kept simple/safe).
        peaks: peaks BED path (required by most callers).
        peaks_source: supply | macs2 when peaks= is not set yet.
        confirm_peaks_source: user confirmed supply vs MACS2.
        skip_peaks_check: ignored. The peaks question stays on until waived.
        macs_peaks_out_name: run_peak_calling out_name when peaks_source=macs2.
        assay: assay of the data (DNase-seq/ATAC-seq/scATAC/deaminase). Selects the
               variant for callers like RGT-HINT (ATAC-seq -> HINT_ATAC).
        motif_db: motif database path (motif-informed callers: TOBIAS/PIQ/CENTIPEDE/...).
        chip_bed: ChIP-label BED (supervised callers: BinDNase/MILLIPEDE).
        tf: target TF name (supervised callers).
        pre_shifted: upstream Tn5 convention already applied — 0 (raw) | 4/-5 | 4/-4.
            Also accepted via extra={"pre_shifted": "..."}. An unknown token is
            unresolved; it is not treated as 4/-5 or as raw.
        confirm_shift: accept the proposed default from plan_cut_shift without an
            explicit pre_shifted value.
        skip_shift_check: ignored. The shift question stays on until waived.
        cell_line: for motif-scope proposals (K562 / GM12878).
        tf_list: custom TF list file, or left empty to use a confirmed cell-line list.
        max_motifs: smoke cap on motif count (also via extra).
        scope_mode: cell_chip | custom_tf_list | config_tf_list | max_motifs | full_library.
        confirm_tf_scope: accept proposed cell_chip scope, or confirm full_library.
        skip_tf_scope_check: ignored. The TF-scope question stays on until waived.
        genome_mode: full_genome | chrom_list | supervised_split | smoke | cross_cell.
        chroms: comma list — prep --chroms subsets BAM+peaks (all callers).
        train_chroms / test_chroms: hold-out for BinDNase or MILLIPEDE supervised.
            cross_cell ignores these and uses chr1–22,X for both training and prediction.
        train_cell: optional BinDNase cross_cell source, K562 or GM12878.
            Not the default. Fills train_chip_bed from the provided ChIP-seq and,
            for DNase-seq or ATAC-seq, train_bam and train_peaks when that
            benchmark dataset is already on disk.
        millipede_mode: unsupervised (catalog default) | supervised.
        confirm_genome_scope: accept full genome (or default supervised split).
        skip_genome_scope_check: ignored. The genome question stays on until waived.
        method_config: keys to change from the situation selection. Omit to keep
            that selection. See plan_method_config.
        confirm_method_config: user accepted the shown settings (and any edits).
        skip_method_config_check: ignored. The method-config question stays on until waived.
        skip_hint_env_check: ignored. The RGT-HINT rgtdata question stays on until waived.
        skip_scprinter_env_check: ignored. The scPrinter cache question stays on until waived.
        genome: hg38 | hg19 | mm39 | mm10, or a supported alias such as GRCh38.
            Required. The configured reference genome is not used when this is omitted.
        input_profile: optional ``inspect_inputs`` report. Its ``alignment.assembly``
            or ``reference.assembly`` is used only when that value is a known build.
        extra: additional {placeholder: value} pairs for the caller's command
            template — e.g. {"train_chroms": "chr1,chr2", "test_chroms": "chr3"}
            for BinDNase / MILLIPEDE supervised; {"mode": "supervised"} for MILLIPEDE.
            BinDNase genome_mode=cross_cell with train_cell='K562' or 'GM12878'
            uses that line's provided ChIP-seq. train_bam and train_peaks are
            filled from the matching on-disk benchmark dataset for DNase-seq
            and ATAC-seq; otherwise pass them in extra. A custom training cell
            passes train_bam, train_peaks, and train_chip_bed without train_cell.

    Method-config gate (every caller)
    ---------------------------------
    Call plan_method_config with assay and library counts and show the table.
    Do not ask the user to choose each setting. prepare_run refuses until
    confirm_method_config=True. Pass method_config only for keys they change,
    together with that confirm. Settings are selected from the in-repo table.

    Prep chain (scATAC / deaminase — not auto-run)
    ----------------------------------------------
    ``prepare_run`` only renders the **caller** job. For scATAC or deaminase
    samples, call ``plan_prep_chain`` first (response also includes
    ``prep_chain_plan``) and run each upstream stage via ``run_prep`` /
    ``run_peak_calling`` in the listed order. See ``docs/prep_chain_benchmark_parity.md``.

    This preview uses its own arguments and confirmation. A full workflow
    still uses the confirmed workflow-plan-1 plan. Submitting the rendered
    command is a separate side effect.
    """
    blocked = _setup_gate("prepare_run", caller=caller)
    if blocked:
        return blocked
    filled = _with_declared_demo(
        bam=bam, peaks=peaks, motif_db=motif_db, tf_list=tf_list,
        cell_line=cell_line, chroms=chroms, pre_shifted=pre_shifted,
        peaks_source=peaks_source, assay=assay, genome=genome,
        max_motifs=max_motifs, n_reads=n_reads, n_fragments=n_fragments,
        n_barcodes=n_barcodes,
    )
    bam = filled["bam"]
    peaks = filled["peaks"]
    motif_db = filled["motif_db"]
    tf_list = filled["tf_list"]
    cell_line = filled["cell_line"]
    chroms = filled["chroms"]
    pre_shifted = filled["pre_shifted"]
    peaks_source = filled["peaks_source"]
    assay = filled["assay"]
    genome = filled["genome"]
    max_motifs = filled["max_motifs"]
    n_reads = filled["n_reads"]
    n_fragments = filled["n_fragments"]
    n_barcodes = filled["n_barcodes"]
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check, stage="prepare_run",
    )
    if wd:
        wd["run_dir"] = _run_dir(out_name)
        return wd

    caller = _canon_registry_name(_registry(), caller)
    info = get_caller(_registry(), caller)
    run_dir = _run_dir(out_name)
    extra = dict(extra or {})
    if genome:
        extra["genome"] = genome.strip()

    method_plan = _plan_method_config(
        caller, method_config,
        confirmed=confirmation_satisfied("method_config", confirm_method_config),
        assay=assay, has_chip=bool(chip_bed))
    if method_plan.get("error"):
        return {"ok": False, "error": method_plan["error"],
                "method_config_plan": method_plan, "run_dir": run_dir}
    if method_plan.get("caller") == "MILLIPEDE" and method_config and "mode" in method_config:
        extra["mode"] = str(method_plan["values"]["mode"])
        extra["millipede_mode"] = str(method_plan["values"]["mode"])

    peaks_genome = genome if genome not in (None, "") else (extra or {}).get("genome")
    peaks_gsize = (extra or {}).get("genome_size")
    if peaks_genome in (None, ""):
        planned_for_peaks = current_request_plan() or {}
        if planned_for_peaks.get("genome_status") == "confirmed":
            peaks_genome = planned_for_peaks.get("genome")
    peaks_gate = _peaks_source_gate(
        stage="prepare_run",
        caller=caller,
        peaks=peaks,
        peaks_source=peaks_source,
        confirm_peaks_source=confirm_peaks_source,
        skip_peaks_check=skip_peaks_check,
        caller_info=info,
        bam=bam,
        assay=assay,
        out_name=out_name,
        macs_peaks_out_name=macs_peaks_out_name,
        genome=None if peaks_genome in (None, "") else str(peaks_genome),
        genome_size=None if peaks_gsize in (None, "") else str(peaks_gsize),
    )
    if peaks_gate:
        peaks_gate["run_dir"] = run_dir
        return peaks_gate

    if (
        normalize_peaks_source(peaks_source) == PEAKS_SOURCE_INTERNAL
        and confirm_peaks_source
    ):
        peaks = None

    bias_plan = _access_bias_gate(
        stage="prepare_run",
        caller=caller,
        naked_bam=naked_bam,
        bias_source=bias_source,
        confirm_bias_strategy=confirm_bias_strategy,
    )
    if bias_plan and bias_plan.get("ok") is False:
        bias_plan["run_dir"] = run_dir
        return bias_plan
    if bias_plan:
        if bias_plan.get("skip_bias_correction"):
            method_config = dict(method_config or {})
            method_config.setdefault("skip_bias_correction", "1")
            extra.setdefault("naked_bam", "")
        elif bias_plan.get("naked_bam"):
            method_config = dict(method_config or {})
            method_config["skip_bias_correction"] = "0"
            method_config["naked_bam"] = str(bias_plan["naked_bam"])
            extra["naked_bam"] = str(bias_plan["naked_bam"])
    elif access_bias_gate_applies(caller=caller):
        extra.setdefault("naked_bam", "")

    # Resolve pre_shifted from first-class arg or extra (arg wins).
    declared = pre_shifted if pre_shifted is not None else extra.get("pre_shifted")
    try:
        declared = normalize_pre_shifted(declared)
    except PreShiftUnresolved as exc:
        return {
            "ok": False,
            "needs_confirmation": True,
            "submitted": False,
            "executed": False,
            "pre_shifted_status": "unresolved",
            "error": str(exc),
            "ask": "Pass pre_shifted as 0, 4/-5, or 4/-4. 4/-5 was not assumed.",
        }

    # Lightweight path/format hints without a container round-trip when possible.
    alignment_hint: dict[str, Any] = {"path": bam}
    low = bam.lower()
    if "fragment" in low or low.endswith(".tsv.gz"):
        alignment_hint["format"] = "fragments"
        alignment_hint["pre_shifted"] = "4/-5"

    plan = _plan_cut_shift(assay=assay, pre_shifted=declared,
                           alignment=alignment_hint, caller=caller)

    if plan.get("needs_confirmation") and not confirmation_satisfied("shift", confirm_shift):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "cut-site shift not confirmed",
            "shift_plan": plan,
            "run_dir": run_dir,
            "next": (
                "Ask the user which pre_shifted applies, then re-call prepare_run "
                "with pre_shifted='0'|'4/-5'|'4/-4', or confirm_shift=True to accept "
                f"the proposal ({plan.get('proposed_pre_shifted')!r}). "
                "Optional: plan_cut_shift(assay=..., bam=...) for a profiled plan."
            ),
        }

    # Apply confirmed / proposed value into the job extras.
    effective = declared if declared is not None else plan.get("proposed_pre_shifted")
    if effective is not None:
        extra["pre_shifted"] = str(effective)
        plan = {**plan, "confirmed": True, "proposed_pre_shifted": str(effective),
                "needs_confirmation": False}

    # --- Motif / TF scope gate (motif-informed multi-motif callers) ---
    scope_mode_eff = scope_mode or extra.get("scope_mode")
    tf_list_eff = tf_list or extra.get("tf_list")
    max_motifs_eff = max_motifs
    if max_motifs_eff is None and extra.get("max_motifs") not in (None, ""):
        try:
            max_motifs_eff = int(extra["max_motifs"])
        except (TypeError, ValueError):
            max_motifs_eff = None
    cell_line_eff = cell_line or extra.get("cell_line")
    chip_for_scope = chip_bed or (
        CFG.chip_bed_map.get(cell_line_eff) if cell_line_eff else None)
    from .genome_refs import (
        explicit_genome_build, genome_clarification_needed, genome_from_input_profile,
    )

    supplied = genome if genome not in (None, "") else extra.get("genome")
    genome_source = "explicit" if supplied not in (None, "") else ""
    if supplied in (None, ""):
        planned_genome = current_request_plan() or {}
        if planned_genome.get("genome_status") == "confirmed":
            supplied = planned_genome.get("genome")
            genome_source = "confirmed_plan"
    genome_eff = explicit_genome_build(None if supplied in (None, "") else str(supplied))
    if supplied not in (None, "") and genome_eff is None:
        return {
            "ok": False,
            "needs_confirmation": True,
            "genome_required": True,
            "error": "genome not established",
            "run_dir": run_dir,
            "next": (
                "The supplied genome is not a supported assembly token. "
                "Ask for hg38, hg19, mm39, or mm10. A file path, directory, "
                "assay, or read count does not establish the genome."
            ),
        }
    if not genome_eff:
        genome_eff = genome_from_input_profile(input_profile)
        if genome_eff:
            genome_source = "inferred"
    if not genome_eff:
        clarified = genome_clarification_needed()
        clarified.update({
            "needs_confirmation": True,
            "genome_required": True,
            "genome": None,
            "genome_status": "unresolved",
            "run_dir": run_dir,
            "next": (
                "Ask which genome assembly applies: hg38, hg19, mm39, or mm10. "
                "The configured reference genome is not used. A file path, directory, "
                "assay, or read count does not establish the genome. An inspect_inputs "
                "report can be passed as input_profile when its assembly is a known build."
            ),
        })
        return clarified
    extra["genome"] = genome_eff
    refs = (CFG.raw.get("references") or {}) if CFG.raw else {}
    tf_by_genome = {
        str(k): str(v) for k, v in (refs.get("tf_list_by_genome") or {}).items()
    }

    tf_plan = _plan_tf_scope(
        caller=caller,
        caller_info=info,
        cell_line=cell_line_eff,
        chip_bed=chip_for_scope,
        tf_list=tf_list_eff,
        max_motifs=max_motifs_eff,
        scope_mode=scope_mode_eff,
        confirm_tf_scope=confirm_tf_scope,
        skip_tf_scope_check=not asks("tf_scope"),
        config_tf_list=CFG.tf_list,
        tf_list_by_cell_line=CFG.tf_list_by_cell_line,
        motif_accessions_by_cell_line=CFG.motif_accessions_by_cell_line,
        chip_bed_map=CFG.chip_bed_map,
        library_motif_count=1019,
        tf=tf,
        motif_db=CFG.motif_db_meme,
        fimo_root=_resolve_fimo_root_for_genome(CFG, genome_eff),
        genome=genome_eff,
        jaspar_metadata=CFG.jaspar_metadata,
        tf_list_by_genome=tf_by_genome,
        cfg=CFG,
    )
    if tf_plan.get("needs_confirmation"):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "motif/TF scope not confirmed",
            "tf_scope_plan": tf_plan,
            "shift_plan": plan,
            "run_dir": run_dir,
            "next": (
                "Call plan_tf_scope(...) and show choices to the user. Then re-call "
                "prepare_run with scope_mode='cell_chip' + cell_line=…, or "
                "tf_list=/path, or max_motifs=N, or scope_mode='full_library' + "
                "confirm_tf_scope=True."
            ),
        }

    # Materialize effective TF list into the run dir when we have names.
    effective_tf_text = tf_plan.get("effective_tf_list_text") or ""
    if effective_tf_text:
        extra["tf_list"] = f"{run_dir}/tf_list.effective.txt"
    elif tf_plan.get("tf_list_path"):
        extra["tf_list"] = str(tf_plan["tf_list_path"])
    if tf_plan.get("motif_accessions_path"):
        extra["motif_accessions"] = str(tf_plan["motif_accessions_path"])
    elif tf_plan.get("motif_accessions_text"):
        extra["motif_accessions"] = f"{run_dir}/motif_accessions.genome_species.txt"
        extra["_motif_accessions_text"] = str(tf_plan["motif_accessions_text"])
    fimo_for_genome = _resolve_fimo_root_for_genome(CFG, genome_eff)
    if fimo_for_genome:
        extra.setdefault("fimo_root", fimo_for_genome)
    if genome_eff:
        extra.setdefault("genome", genome_eff)
    if tf_plan.get("max_motifs"):
        extra["max_motifs"] = str(int(tf_plan["max_motifs"]))
    elif tf_plan.get("scope_mode") == "full_library":
        extra["max_motifs"] = "0"

    # --- Genomic range gate (all callers) ---
    genome_mode_eff = genome_mode or extra.get("genome_mode")
    chroms_eff = chroms if chroms is not None else extra.get("chroms")
    train_eff = train_chroms if train_chroms is not None else extra.get("train_chroms")
    test_eff = test_chroms if test_chroms is not None else extra.get("test_chroms")
    millipede_mode_eff = (
        millipede_mode if millipede_mode is not None
        else extra.get("millipede_mode") or extra.get("mode")
    )
    # scPrinter also accepts region_chroms — keep in sync when only one is set.
    if not chroms_eff and extra.get("region_chroms"):
        chroms_eff = extra.get("region_chroms")

    train_cell_eff = train_cell if train_cell is not None else extra.get("train_cell")

    def _cross_cell_path_set(key: str) -> bool:
        value = str(extra.get(key) or "").strip()
        return bool(value) and not value.startswith("{")

    genome_plan = _plan_genome_scope(
        caller=caller,
        caller_info=info,
        peaks=peaks,
        genome_mode=genome_mode_eff,
        chroms=chroms_eff,
        train_chroms=train_eff,
        test_chroms=test_eff,
        train_cell=train_cell_eff,
        millipede_mode=millipede_mode_eff,
        cross_cell_sources_supplied=all(
            _cross_cell_path_set(key)
            for key in ("train_bam", "train_peaks", "train_chip_bed")
        ),
        confirm_genome_scope=confirm_genome_scope,
        skip_genome_scope_check=not asks("genome_scope"),
    )
    if genome_plan.get("needs_confirmation"):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": genome_plan.get("error") or "genomic range not confirmed",
            "genome_plan": genome_plan,
            "tf_scope_plan": tf_plan,
            "shift_plan": plan,
            "run_dir": run_dir,
            "next": genome_plan.get("next") or (
                "Call plan_genome_scope(...) and show choices. Then prepare_run with "
                "confirm_genome_scope=True, chroms=..., or train_chroms/test_chroms "
                "(supervised only)."
            ),
        }

    if genome_plan.get("chroms"):
        extra["chroms"] = str(genome_plan["chroms"])
        uses_region = any(
            "{region_chroms}" in (
                (c.get("run") if isinstance(c, dict) else str(c)) or ""
            )
            for c in (info.get("commands") or [])
        )
        if uses_region:
            extra.setdefault("region_chroms", str(genome_plan["chroms"]))
    # Inject train/test only when this caller/mode needs a hold-out split.
    if genome_plan.get("needs_train_test_split"):
        if genome_plan.get("train_chroms"):
            extra["train_chroms"] = str(genome_plan["train_chroms"])
        if genome_plan.get("test_chroms"):
            extra["test_chroms"] = str(genome_plan["test_chroms"])
    else:
        # Avoid leaving accidental train/test from extra when unsupervised MILLIPEDE.
        extra.pop("train_chroms", None)
        extra.pop("test_chroms", None)
    if str(genome_plan.get("chrom_mode") or "") == "cross_cell":
        extra["chrom_mode"] = "cross_cell"
        cell = str(genome_plan.get("train_cell") or "")
        if cell:
            filled = _provided_cross_cell_inputs(CFG, cell, assay)
            for key in ("train_bam", "train_peaks", "train_chip_bed"):
                if filled.get(key):
                    extra.setdefault(key, filled[key])
            if filled.get("dataset"):
                genome_plan["train_dataset"] = filled["dataset"]
            if not str(chip_bed or "").strip() and filled.get("train_chip_bed"):
                chip_bed = filled["train_chip_bed"]
                note = (
                    f"target chip_bed uses the provided {cell} ChIP-seq to label sites. "
                    "The model is fit on that ChIP-seq and this BAM is scored on chr1–22,X."
                )
                notes = genome_plan.setdefault("warnings", [])
                if note not in notes:
                    notes.append(note)
        missing = [
            key for key in ("train_bam", "train_peaks", "train_chip_bed")
            if not str(extra.get(key) or "").strip() or str(extra.get(key)).startswith("{")
        ]
        if missing:
            return {
                "ok": False,
                "needs_confirmation": True,
                "error": "cross_cell requires " + ", ".join(missing),
                "genome_plan": genome_plan,
                "tf_scope_plan": tf_plan,
                "shift_plan": plan,
                "run_dir": run_dir,
                "next": (
                    "Choose train_cell='K562' or 'GM12878' so the provided ChIP-seq "
                    "is used, with that line's DNase or ATAC BAM and peaks when they "
                    "are already on disk. Otherwise pass extra train_bam, train_peaks, "
                    "and train_chip_bed. Training and prediction both use chr1–22,X."
                ),
            }

    if method_plan.get("needs_confirmation"):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "method config not confirmed",
            "method_config_plan": method_plan,
            "genome_plan": genome_plan,
            "tf_scope_plan": tf_plan,
            "shift_plan": plan,
            "run_dir": run_dir,
            "next": method_plan.get("next"),
        }

    from .chromosome_gate import check_local_inputs, execution_block
    from .genome_refs import resolve_genome_build

    _chrom_build, _chrom_fasta, _chrom_sizes = resolve_genome_build(CFG, genome_eff)
    chrom_inputs = {
        "genome": genome_eff,
        "genome_confirmation": "inferred" if genome_source == "inferred" else "confirmed",
        "bam": bam,
        "peaks": peaks,
        "peaks_origin": "macs2" if normalize_peaks_source(peaks_source) == "macs2" else "user",
        "fasta": _chrom_fasta,
        "chrom_sizes": _chrom_sizes,
        "fimo": extra.get("fimo_hits") or extra.get("fimo_tsv"),
        "caller": caller,
        "caller_profile": info.get("chromosome_profile") if isinstance(info, dict) else None,
        "requested_chromosomes": chroms_eff,
        "require_reference": True,
    }
    chrom_report = check_local_inputs(**chrom_inputs)
    blocked_chrom = execution_block(chrom_report)
    if blocked_chrom:
        blocked_chrom["run_dir"] = run_dir
        return blocked_chrom
    format_result = _adapt_prepare_peaks(
        run_dir=run_dir,
        peaks=peaks,
        genome=genome_eff,
        fasta=_chrom_fasta,
        chrom_sizes=_chrom_sizes,
        caller=caller,
        pre_inspection=chrom_report,
    )
    if format_result.get("status") == "BLOCKED":
        return {
            "ok": False,
            "submitted": False,
            "executed": False,
            "run_dir": run_dir,
            "error": format_result.get("reason") or "chromosome format adaptation failed",
            "chromosome_format": format_result,
            "chromosome_compatibility": chrom_report,
        }
    if format_result.get("outputs", {}).get("peaks"):
        peaks = format_result["outputs"]["peaks"]
        chrom_inputs["peaks"] = peaks

    from .runs import placeholders_in

    used_placeholders = placeholders_in(info)
    env_block: dict[str, Any] | None = None

    if asks("hint_env") and "rgtdata" in used_placeholders:
        from .genome_refs import resolve_genome_build
        from .readiness import _hint_rgtdata_probe_rows

        build_hint, _, _ = resolve_genome_build(CFG, genome or extra.get("genome"))
        probe = [p for _, p in _hint_rgtdata_probe_rows(CFG, build_hint) if p.startswith("/")]
        present = _exec_exists_map(probe) if probe else {}
        hint_env = _assess_hint_rgtdata(CFG, build_hint, present=present)
        if not hint_env.get("ok"):
            env_block = {
                "ok": False,
                "error": "RGT-HINT rgtdata environment not ready",
                "hint_rgtdata": hint_env,
                "next": (
                    "Run ensure_hint_rgtdata(out_name='hint_rgtdata', fetch_genome=True) "
                    "on a networked login/build node, verify references.rgtdata, then "
                    "check_run_readiness(caller='RGT-HINT', ...) and re-call prepare_run."
                ),
            }

    if env_block is None and asks("scprinter_env") and "scprinter_data" in used_placeholders:
        from .readiness import _scprinter_cache_probe_rows

        probe = [p for _, p in _scprinter_cache_probe_rows(CFG) if p.startswith("/")]
        present = _exec_exists_map(probe) if probe else {}
        sc_env = _assess_scprinter_cache(CFG, present=present)
        if not sc_env.get("ok"):
            env_block = {
                "ok": False,
                "error": "scPrinter cache environment not ready",
                "scprinter_cache": sc_env,
                "next": (
                    "Run bootstrap_scprinter_offline_cache(cache=..., submit=True) or "
                    "ensure_scprinter_cache(out_name='scprinter_cache', fetch=True) "
                    "on a networked login/build node (needs references.genome_fasta), "
                    f"verify references.scprinter_data, then check_run_readiness("
                    f"caller={caller!r}, ...) and re-call prepare_run."
                ),
            }

    if env_block is not None:
        env_block.update({
            "method_config_plan": method_plan,
            "genome": genome_eff,
            "genome_plan": genome_plan,
            "tf_scope_plan": tf_plan,
            "shift_plan": plan,
            "run_dir": run_dir,
        })
        return env_block

    counted = _apply_measured_library(
        _measure_library(bam, assay),
        n_reads=n_reads, n_fragments=n_fragments, n_barcodes=n_barcodes)
    n_reads = counted["n_reads"]
    n_fragments = counted["n_fragments"]
    n_barcodes = counted["n_barcodes"]
    spec, build_err = _build_caller_spec_safe(
        CFG, info, caller, outdir=run_dir, bam=bam, peaks=peaks,
        assay=assay, motif_db=motif_db, chip_bed=chip_bed, tf=tf,
        sample=out_name, depth=depth, n_reads=n_reads,
        n_fragments=n_fragments, n_barcodes=n_barcodes,
        n_cut_sites=n_cut_sites,
        count_source=counted["count_source"],
        count_note=counted["count_note"],
        bam_path=bam,
        extra=extra,
        method_values=method_plan.get("values"),
    )
    if build_err is not None:
        build_err["run_dir"] = run_dir
        return build_err
    # Surface the shift decision on the job warnings so it is visible in spec.json.
    if plan.get("rationale"):
        spec.warnings.insert(0, f"cut-shift: {plan['rationale']}")
    if tf_plan.get("rationale") and tf_plan.get("gated"):
        spec.warnings.insert(0, f"tf-scope: {tf_plan['rationale']}")
    if genome_plan.get("rationale"):
        spec.warnings.insert(0, f"genome-scope: {genome_plan['rationale']}")
    if method_plan.get("changed"):
        spec.warnings.insert(0, "method-config overrides: " + ", ".join(method_plan["changed"]))
    else:
        spec.warnings.insert(0, "method-config: catalog defaults")
    ds_pct = 100
    if depth:
        m = re.match(r"^(\d+)\s*pct$", str(depth).strip(), re.I)
        if m:
            ds_pct = int(m.group(1))
    if extra.get("pct"):
        ds_pct = int(extra["pct"])
    prep_chain_plan = _plan_prep_chain(
        assay=assay,
        caller=caller,
        input_kind=infer_input_kind(bam=bam),
        downsample_pct=ds_pct,
        downsample_seed=int(extra.get("seed") or 0),
        paired_scatac=extra.get("paired_scatac") in ("1", "true", "True", True),
    )
    if prep_chain_plan.get("ok") is False:
        refused = str(prep_chain_plan.get("error") or "prep chain refused this input")
        if refused not in spec.warnings:
            spec.warnings.append(refused)
    for w in prep_chain_plan.get("warnings") or []:
        if w not in spec.warnings:
            spec.warnings.append(w)
    _prep_steps = prep_chain_plan.get("steps") or []
    _first = str(_prep_steps[0].get("mcp_stage") if _prep_steps else "")
    if _first in ("scatac_pseudobulk", "bedpe_pseudobulk", "deaminase_prep", "pseudocutsite"):
        hint = (
            "Upstream prep: run plan_prep_chain stages before this caller "
            "(see prep_chain_plan / docs/prep_chain_benchmark_parity.md)."
        )
        if hint not in spec.warnings:
            spec.warnings.insert(0, hint)
    spec.files[f"{run_dir}/method_config.env"] = confirmed_env(
        caller, method_config)
    ex = _executor()
    create_block = workspace_create_gate(
        CFG, confirm=confirm_create_dirs, stage="prepare_run",
    )
    if create_block:
        create_block.update({
            "run_dir": run_dir,
            "output_dir": spec.output_dir,
            "shift_plan": plan,
            "tf_scope_plan": tf_plan,
            "genome_plan": genome_plan,
            "method_config_plan": method_plan,
            "prep_chain_plan": prep_chain_plan,
            "warnings": spec.warnings,
            "next": (
                "Directory creation is covered by the one plan agreement, together with "
                "image pulls, environment installation, reference and other downloads, "
                "and job submission. Pass confirm_create_dirs=True from that agreement. "
                "Do not ask again."
            ),
        })
        return create_block
    touch = touch_workspace_dirs(
        CFG, ex, confirm_create_dirs=True, stage="prepare_run",
    )
    if touch:
        touch["run_dir"] = run_dir
        return touch
    mk = ex.mkdirs(run_dir)
    if not mk.ok:
        return {"ok": False, "error": f"could not create {run_dir}: {mk.stderr}",
                "run_dir": run_dir, "shift_plan": plan, "tf_scope_plan": tf_plan,
                "genome_plan": genome_plan}
    if effective_tf_text:
        ex.write_file(f"{run_dir}/tf_list.effective.txt", effective_tf_text)
    ma_text = extra.pop("_motif_accessions_text", None)
    if ma_text and extra.get("motif_accessions"):
        ex.write_file(str(extra["motif_accessions"]), ma_text)
    if tf_plan.get("gated"):
        ex.write_file(f"{run_dir}/tf_scope.json", json.dumps(tf_plan, indent=2))
    ex.write_file(f"{run_dir}/genome_scope.json", json.dumps(genome_plan, indent=2))
    for path, content in spec.files.items():
        ex.mkdirs(str(Path(path).parent))
        ex.write_file(path, content)
    if genome_source == "inferred":
        note = "genome confirmation: required"
        if note not in spec.warnings:
            spec.warnings.append(note)
    payload = spec.as_dict()
    payload["chromosome_compatibility"] = chrom_report
    payload["chromosome_inputs"] = chrom_inputs
    payload["chromosome_format"] = format_result
    payload["shift_plan"] = plan
    payload["tf_scope_plan"] = tf_plan
    payload["genome_plan"] = genome_plan
    payload["method_config_plan"] = method_plan
    payload["prep_chain_plan"] = prep_chain_plan
    written = _write_run_spec(
        ex, run_dir, payload, source="prepare_run", job_stage=spec.stage,
    )
    if not written.ok:
        return {"ok": False, "error": written.stderr or written.stdout, "run_dir": run_dir}
    from .workspace_binding import save_workspace_snapshot

    stored = current_request_plan() or {}
    user_inputs = stored.get("user_inputs") if isinstance(stored.get("user_inputs"), dict) else {}
    snapshot_saved = save_workspace_snapshot(
        CFG,
        ex,
        run_dir,
        out_name=out_name,
        table_a=[],
        table_b=[],
        user_inputs=user_inputs,
    )
    if spec.library:
        n_tfs = tf_plan.get("n_tfs")
        if isinstance(n_tfs, int) and n_tfs > 0:
            spec.library["n_tfs"] = n_tfs
        if cell_line_eff:
            spec.library["cell_line"] = cell_line_eff
        if out_name:
            spec.library["sample"] = out_name
        ex.write_file(f"{run_dir}/library.json", json.dumps(spec.library, indent=2))
    ex.chmod_group(run_dir)
    runtime_estimate = estimate_runtime(
        caller, assay=assay, depth=depth,         n_reads=n_reads,
        n_fragments=n_fragments, n_barcodes=n_barcodes,
        n_cut_sites=n_cut_sites,
        count_source=counted["count_source"], count_note=counted["count_note"],
        n_groups=tf_plan.get("n_tfs") if isinstance(tf_plan.get("n_tfs"), int) else None,
        cell_line=cell_line_eff, sample=out_name)
    from .job_health import _plan_for
    from .step_eta import forecast_steps, launch_context

    planned = current_request_plan() or {}
    recorded = planned.get("step_estimates") if isinstance(planned.get("step_estimates"), dict) else None
    if isinstance(recorded, dict) and (
        recorded.get("locked_steps") or recorded.get("setup_steps") or recorded.get("steps")
    ):
        step_estimates = recorded
    else:
        stage_list = planned.get("stages") if isinstance(planned.get("stages"), list) else None
        try:
            phenotypes = user_inputs.get("phenotype_data") if isinstance(user_inputs, dict) else None
            n_traits = len(phenotypes) if isinstance(phenotypes, list) and phenotypes else None
            step_estimates = forecast_steps(
                caller=caller,
                assay=assay,
                depth=depth,
                n_reads=n_reads,
                n_fragments=n_fragments,
                n_barcodes=n_barcodes,
                n_cut_sites=n_cut_sites,
                count_source=counted["count_source"],
                count_note=counted["count_note"],
                plan=_plan_for(caller, stage_list),
                launch=launch_context(
                    chroms=str(extra.get("chroms") or "") or None,
                    genome=genome_eff or genome,
                ),
                probe_downloads=False,
                n_groups=tf_plan.get("n_tfs") or tf_plan.get("max_motifs"),
                n_libraries=(
                    user_inputs.get("n_libraries") if isinstance(user_inputs, dict) else None
                ),
                n_traits=n_traits,
                cell_line=cell_line_eff,
                sample=out_name,
            )
        except Exception as exc:
            step_estimates = {"available": False, "steps": [], "text": f"step times could not be computed: {exc}"}
    from .genome_refs import resolve_genome_build

    _ready_build, ready_fasta, ready_sizes = resolve_genome_build(CFG, genome_eff)
    ready_params = {
        "bam": bam or "",
        "peaks": peaks or "",
        "genome": genome_eff,
        "genome_fasta": ready_fasta,
        "chrom_sizes": ready_sizes,
    }
    for key in ("motif_db", "fimo_root", "chip_bed", "tf", "blacklist", "tf_list"):
        if extra.get(key):
            ready_params[key] = extra[key]
    assessment = _assess_caller_execution(
        caller, info, spec,
        genome_confirmed=genome_source != "inferred",
        params=ready_params,
    )
    probe = assessment.get("execution_probe")
    if isinstance(probe, dict) and probe:
        spec_read = ex.read_file(f"{run_dir}/spec.json", max_bytes=None)
        if spec_read.ok and spec_read.stdout.strip():
            try:
                spec_doc = json.loads(spec_read.stdout)
            except json.JSONDecodeError:
                spec_doc = {}
            if isinstance(spec_doc, dict):
                spec_doc["execution_probe"] = probe
                ex.write_file(f"{run_dir}/spec.json", json.dumps(spec_doc, indent=2))
    if assessment["execution_ready"]:
        next_step = f"submit_job(run_dir='{run_dir}')"
        resume_hint = None
    else:
        next_step = (
            "execution_ready is false. Do not call submit_job until the "
            "missing execution conditions are satisfied. "
            + "; ".join(assessment["missing"])
        )
        resume_hint = (
            f"Call check_run_readiness(caller={caller!r}, genome={genome_eff!r}, "
            f"bam={bam!r}, peaks={peaks or ''!r}) on the execution host, resolve "
            "every blocker, then re-call prepare_run with the same arguments."
        )
    return {"ok": True, "run_dir": run_dir, "output_dir": spec.output_dir,
            "plan_ready": assessment["plan_ready"],
            "execution_ready": assessment["execution_ready"],
            "execution_completed": False,
            "missing": assessment["missing"],
            "missing_inputs": assessment["missing_inputs"],
            "execution_probe": probe if isinstance(probe, dict) else {},
            "resume_hint": resume_hint,
            "runtime_estimate": runtime_estimate,
            "step_estimates": step_estimates,
            "image": spec.image_ref, "image_pull": spec.image_pull,
            "inner_cmd": spec.inner_cmd, "warnings": spec.warnings,
            "workspace_snapshot": snapshot_saved,
            "shift_plan": plan,
            "tf_scope_plan": tf_plan,
            "genome_plan": genome_plan,
            "method_config_plan": method_plan,
            "prep_chain_plan": prep_chain_plan,
            "genome": genome_eff,
            "pre_shifted": extra.get("pre_shifted"),
            "tf_list": extra.get("tf_list"),
            "chroms": extra.get("chroms"),
            "train_chroms": extra.get("train_chroms"),
            "test_chroms": extra.get("test_chroms"),
            "chromosome_compatibility": chrom_report,
            "next": next_step}


def _caller_build_failure(exc: ValueError) -> dict[str, Any]:
    text = str(exc)
    missing: list[str] = []
    if "container_runtime" in text:
        missing.append("container runtime is not docker or apptainer")
    payload = {
        "ok": False,
        "plan_ready": False,
        "execution_ready": False,
        "execution_completed": False,
        "submitted": False,
        "executed": False,
        "error": text,
        "missing": missing or [text],
        "hint": (
            "Set execution.container_runtime to docker or apptainer in the site "
            "YAML, or export FOOTPRINT_MCP_CONTAINER_RUNTIME before starting MCP."
        ),
    }
    if "not listed for this caller" in text:
        payload["needs_confirmation"] = True
        payload["needs_input"] = ["caller", "assay"]
        payload["ask"] = (
            "This caller does not support the declared assay. "
            "Show the caller, the assay, and the assays listed for that caller, "
            "then ask the user to choose another caller or another assay."
        )
        payload["next"] = payload["ask"]
        payload["hint"] = payload["ask"]
    return payload


def _build_caller_spec_safe(*args: Any, **kwargs: Any) -> tuple[JobSpec | None, dict[str, Any] | None]:
    try:
        return build_caller_spec(*args, **kwargs), None
    except ValueError as exc:
        return None, _caller_build_failure(exc)


def _genome_confirmed_for_spec(warnings: list[Any]) -> bool:
    """A profile-only genome is not confirmation. An explicit tool genome is."""
    if any("genome confirmation: required" in str(warning) for warning in warnings or []):
        return False
    plan = current_request_plan() or {}
    status = plan.get("genome_status")
    if status == "confirmed":
        return True
    if status in {"inferred", "unresolved"}:
        return False
    return True


def _assess_caller_execution(
    caller: str,
    entry: dict[str, Any],
    spec: Any,
    *,
    genome_confirmed: bool | None,
    params: dict[str, Any] | None = None,
    scan_command: bool = False,
) -> dict[str, Any]:
    from .independent_caller import assess_on_executor

    return assess_on_executor(
        CFG, caller, entry, spec, _executor(),
        genome_confirmed=genome_confirmed,
        params=params,
        scan_command=scan_command,
    )


def _spec_execution_refusal(spec: dict[str, Any]) -> dict[str, Any] | None:
    """Block caller and benchmark launches. Downstream stages keep their own checks."""
    from .independent_caller import submission_block

    stage = str(spec.get("stage") or "")
    caller = spec.get("caller")
    if stage not in {"caller", "benchmark"} or not caller:
        return None
    try:
        entry = get_caller(_registry(), str(caller))
    except KeyError as exc:
        return submission_block({
            "plan_ready": False,
            "execution_ready": False,
            "error": str(exc),
            "missing": [str(exc)],
            "missing_inputs": [],
        })
    warnings = list(spec.get("warnings") or [])
    if stage == "benchmark":
        visible = [
            str(warning).split(":", 1)[1].strip()
            for warning in warnings
            if str(warning).startswith("caller:")
        ]
    else:
        visible = warnings

    class _View:
        def __init__(self) -> None:
            self.inner_cmd = spec.get("inner_cmd") or ""
            self.warnings = visible
            self.output_dir = spec.get("output_dir") or ""

    library = spec.get("library") if isinstance(spec.get("library"), dict) else {}
    params: dict[str, Any] = {}
    if library.get("bam"):
        params["bam"] = library.get("bam")
    stored_probe = spec.get("execution_probe")
    from .execution_probe import probe_stale

    if probe_stale(stored_probe, CFG):
        pass  # live assessment below is authoritative
    assessment = _assess_caller_execution(
        str(caller), entry, _View(),
        genome_confirmed=_genome_confirmed_for_spec(warnings),
        params=params,
        scan_command=stage == "caller",
    )
    if (
        isinstance(stored_probe, dict)
        and stored_probe
        and probe_stale(stored_probe, CFG)
        and assessment.get("execution_ready")
    ):
        assessment = {
            **assessment,
            "execution_ready": False,
            "missing": [
                *(assessment.get("missing") or []),
                "stored execution_probe is stale; re-run prepare_run or check_run_readiness",
            ],
        }
    return submission_block(assessment)


@mcp.tool()
@managed_science_tool("caller")
def submit_job(run_dir: str, ensure_image: bool = True,
               run_now: bool | None = None,
               confirm_workdir: bool = False,
               skip_workdir_check: bool = False) -> dict[str, Any]:
    """Submit a previously prepared run (reads run_dir/spec.json).

    Args:
        run_dir: directory produced by prepare_run.
        ensure_image: pull the container image on the submit host first (compute
            nodes have no network, so pulls must happen here, not in the job).
        run_now: choose how the job is launched, overriding config for this call.
            True  -> run it here and now, detached (nohup), no queue.
            False -> submit to the scheduler configured in config.yaml.
            None  -> use the configured scheduler (the default).

            This only changes the LAUNCH. The command itself was already rendered
            by prepare_run against the configured mode and container_runtime, so
            run_now cannot move a job between machines or between apptainer and
            docker — for that, change config.yaml and re-run prepare_run.
        confirm_workdir: user confirmed runs_root (see plan_workdir).
        skip_workdir_check: automation only.

    The prepared spec names the job. This function launches that spec. It does
    not treat every submission as footprint calling, and it does not require
    BAM or peaks for a reference, setup, or downstream job. Launch permission
    is the science lease or the auxiliary authorization already held.
    """
    blocked = _setup_gate("submit_job")
    if blocked:
        blocked["run_dir"] = run_dir
        return blocked
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check, stage="submit_job",
    )
    if wd:
        wd["run_dir"] = run_dir
        return wd
    if not is_safe_path(run_dir):
        return {"ok": False, "error": f"unsafe run_dir: {run_dir}"}
    ex = _executor()
    from .setup_progress import setup_blocks_submit
    from .job_submit import image_blocks_submit

    blocked_setup = setup_blocks_submit(CFG, ex)
    if blocked_setup:
        blocked_setup["run_dir"] = run_dir
        return blocked_setup
    read = ex.read_file(f"{run_dir}/spec.json", max_bytes=None)
    if not read.ok or not read.stdout.strip():
        return {"ok": False, "error": f"no spec.json in {run_dir} (run prepare_run first)"}
    spec = json.loads(read.stdout)
    from .chromosome_gate import execution_block, launch_from_spec

    chrom_gate = launch_from_spec(spec)
    blocked_chrom = execution_block(chrom_gate)
    if blocked_chrom:
        blocked_chrom["run_dir"] = run_dir
        blocked_chrom["submitted"] = False
        blocked_chrom["executed"] = False
        return blocked_chrom
    refusal = _spec_execution_refusal(spec)
    if refusal:
        refusal["run_dir"] = run_dir
        return refusal

    image_note = None
    if ensure_image:
        # Ensure every image the job uses (multi-container tools have several).
        to_ensure = spec.get("images") or (
            [{"ref": spec.get("image_ref"), "pull": spec.get("image_pull")}]
            if spec.get("image_ref") else [])
        notes = []
        for im in to_ensure:
            if not im.get("ref"):
                continue
            img = ex.ensure_image(im["ref"], im.get("pull"))
            installing = image_blocks_submit(img)
            if installing:
                from .setup_progress import bars_for_recorded_setup

                installing["run_dir"] = run_dir
                installing["bars"] = bars_for_recorded_setup(CFG, ex)
                return installing
            notes.append(f"{im['ref']}: {'ok' if img.ok else (img.stderr or img.stdout)}")
            if not img.ok:
                return {"ok": False, "error": f"container image not available: {im['ref']} "
                        f"({img.stderr or img.stdout})",
                        "hint": "publish/stage the image or set ensure_image=false to submit anyway",
                        "run_dir": run_dir}
        image_note = "; ".join(notes)

    # Per-call launch override. Copy the execution config so a concurrent call
    # is unaffected; mutating the shared one would leak across requests.
    launch_ex, scheduler_used = ex, CFG.execution.scheduler
    if run_now is not None:
        want = "none" if run_now else CFG.execution.scheduler
        if want == "none" and CFG.execution.scheduler != "none":
            cfg2 = copy.copy(CFG.execution)
            cfg2.scheduler = "none"
            launch_ex = Executor(cfg2)
            launch_ex.host_config = CFG
            scheduler_used = "none"
        elif not run_now and CFG.execution.scheduler == "none":
            return {"ok": False, "run_dir": run_dir,
                    "error": "run_now=false asks for a scheduler, but config.yaml has "
                             "scheduler: none — there is nothing to submit to.",
                    "hint": "set execution.scheduler in config.yaml, or use run_now=true"}

    from .chromosome_gate import refuse_submit

    remote_refused = refuse_submit(launch_ex, run_dir, execution=str(spec.get("inner_cmd") or ""))
    if remote_refused:
        remote_refused["run_dir"] = run_dir
        return remote_refused
    if getattr(getattr(launch_ex, "cfg", None), "mode", "") == "ssh":
        launch_ex._chromosome_gate_done = run_dir

    res, job_id = launch_ex.submit(
        run_dir=run_dir, job_name=spec["job_name"], inner_cmd=spec["inner_cmd"],
        partition=spec["partition"], cpus=spec["cpus"], mem=spec["mem"],
        time=spec["time"], gres=spec.get("gres"),
    )
    if not res.ok or not job_id:
        return {"ok": False, "error": res.stderr or res.stdout,
                "command": res.command, "run_dir": run_dir}
    ex.write_file(f"{run_dir}/job.json",
                  json.dumps({"job_id": job_id, "submitted_at": time.time(),
                              "scheduler": scheduler_used}, indent=2))
    ex.chmod_group(run_dir)
    launched = {"ok": True, "run_dir": run_dir, "job_id": job_id, "image": image_note,
            "scheduler": CFG.execution.scheduler, "warnings": spec.get("warnings", []),
            "submitted": True, "execution_completed": False}
    if chrom_gate and not getattr(launch_ex, "chromosome_inspection", None):
        launched["chromosome_compatibility"] = chrom_gate
    elif getattr(launch_ex, "chromosome_inspection", None):
        launched["chromosome_compatibility"] = launch_ex.chromosome_inspection
    return launched


def _validated_genome(
    genome: str | None,
    extra: dict | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """A build the caller supplied. Configuration hg38 does not qualify."""
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    raw = genome
    if not str(raw or "").strip() and isinstance(extra, dict):
        raw = extra.get("genome")
    build = explicit_genome_build(None if raw is None else str(raw))
    if not build:
        return None, genome_clarification_needed()
    return build, None


def _extra_with_genome(extra: dict | None, build: str) -> dict[str, Any]:
    merged = dict(extra or {})
    merged["genome"] = build
    return merged


def _formal_downstream_contract(stage: str) -> dict[str, Any] | None:
    """None means this call has no bound task and keeps its explicit arguments.

    A bound task uses the frozen contract even when this call has no science lease.
    Missing the lease is not a way around that contract.
    """
    from .execution_entry import frozen_downstream_override
    from .task_plan import resolve_downstream_contract

    binding = frozen_downstream_override(stage)
    if binding is None:
        plan = _active_frozen_plan()
        if plan is None:
            return None
        if not isinstance(plan.get("workflow"), dict):
            return plan
        binding = resolve_downstream_contract(plan, stage)
    if binding.get("skipped"):
        return {"ok": True, "skipped": True, "stage": stage, "argv": {}, "required_args": []}
    if not binding.get("ok"):
        return {
            "ok": False,
            "executes": False,
            "submit": False,
            "lifecycle": "BLOCKED",
            "needs_confirmation": True,
            "error": binding.get("reason") or "BLOCKED",
            "stage": stage,
            "artifact": binding.get("artifact"),
            "artifact_status": binding.get("artifact_status"),
            "ask": binding.get("ask") or (
                "A required artifact is not READY. Ask whether to run the step that "
                "produces it, or ask the user to provide the file. Downstream does "
                "not consume an unready artifact."
            ),
        }
    return binding


def _active_frozen_plan() -> dict[str, Any] | None:
    """The frozen plan for this call, or None when the call is outside a task.

    A science lease wins. A bound frozen task is the same contract for public
    QC, consensus, and report tools, which do not open their own science lease.
    """
    from .context_manager import require_bound_task
    from .execution_entry import _LEASE
    from .task_plan import load_plan

    lease = _LEASE.get()
    if lease is not None:
        loaded = load_plan(lease.task_id, manager=lease.manager, revision=lease.plan_revision)
        plan = loaded.get("plan") if loaded.get("ok") else None
        if not isinstance(plan, dict):
            return {
                "ok": False,
                "executes": False,
                "submit": False,
                "lifecycle": "BLOCKED",
                "error": "frozen_plan_required",
            }
        return plan
    ident = require_bound_task()
    if not ident.get("ok"):
        return None
    loaded = load_plan(str(ident["task_id"]))
    plan = loaded.get("plan") if loaded.get("ok") else None
    if not isinstance(plan, dict) or not plan.get("frozen"):
        return None
    return plan


def _formal_registered_bed() -> dict[str, Any] | None:
    """None outside a frozen task. Otherwise only a READY caller.footprints path."""
    from .task_plan import consume_registered_artifact

    plan = _active_frozen_plan()
    if plan is None:
        return None
    if not isinstance(plan.get("workflow"), dict):
        return plan
    return consume_registered_artifact(plan, "caller.footprints")


def _formal_consensus_inputs(runs: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """A frozen task cannot turn a run directory into a footprint identity."""
    from .task_plan import consensus_inputs_from_contract

    plan = _active_frozen_plan()
    if plan is None:
        return None
    if not isinstance(plan.get("workflow"), dict):
        return plan
    return consensus_inputs_from_contract(plan, runs)


@mcp.tool()
@managed_science_tool()
def run_downstream(stage: str, out_name: str, footprint_bed: str | None = None,
                   chip_bed: str | None = None, pip_bed: str | None = None,
                   sumstats: str | None = None, motif_db: str | None = None,
                   tf: str | None = None, tf_list: str | None = None,
                   annotations: str | None = None, footprint_dir: str | None = None,
                   peaks: str | None = None, trait_id: str | None = None,
                   gwas_n: int | None = None, extra: dict[str, str] | None = None,
                   submit: bool = False, ensure_image: bool = True,
                   caller: str | None = None,
                   genome: str | None = None) -> dict[str, Any]:
    """Prepare/submit a downstream analysis in its own container.

    Stages: motif | motif_import | footprint_consensus | unannotated_consensus |
    evaluate | mpbs_peak | ldsc | gchromvar | finemapping.

    mpbs_peak writes metrics.json from peaks, FIMO, ChIP, and the footprint BED
    when that file is missing. Pass peaks,
    footprint_bed, chip_bed, and tf_list. An existing status=ok file is kept
    unless extra force=1.

    Prefer the dedicated tools when you only need one GWAS stage:
      ``run_ldsc``, ``run_finemapping``, ``run_gchromvar``, or the composite
      ``run_gwas`` (finemap → ldsc → optional gchromvar). ``run_downstream``
      remains the generic escape hatch for every registered stage.
    Refuses until ``plan_request`` is confirmed and this stage is on that path.
    - motif (motif-agnostic): FIMO∩ → footprints_scored.bed + annotations.
    - motif_import (motif-informed native): map caller BED col4 labels → annotations
      without a second FIMO pass (TOBIAS/PIQ/CENTIPEDE/msCentipede/BinDNase).
    - evaluate reports per-TF AUPRC (needs `annotations`) and a global AUPRC;
      pass the motif stage's footprints_scored.bed as footprint_bed. Default
      filters: Neph/FLR DHS-in-peaks; PIQ min-score 0.7; CENTIPEDE/msCentipede 0.5.
    - ldsc needs a footprint BED + sumstats (partitioned heritability; no PIP) and
      the LDSC reference bundle from references.ldsc_ref_root.
    - finemapping turns sumstats into the PIP BED, using references.ld_reference_template
      and gwas_n (the GWAS sample size SuSiE requires).
    - gchromvar REQUIRES that PIP BED (run 'finemapping' first if absent) and compares
      cell types, so footprint_dir must hold >= 2 BEDs, one per cell type.

    Args:
        stage: one of the downstream stages above.
        out_name: run directory name under runs_root.
        footprint_bed: footprint BED to analyze (motif/evaluate/ldsc/gchromvar).
        chip_bed: ChIP ground-truth BED, TF name in column 4 (evaluate).
        pip_bed: finemapping PIP BED (required for gchromvar).
        sumstats: GWAS summary statistics (ldsc/finemapping).
        motif_db: motif database (motif stage).
        tf: target TF (where relevant).
        tf_list: TF list file, one name per line (motif/evaluate); defaults to
            references.tf_list from the config.
        annotations: footprint_tf_annotations.tsv from a previous motif run,
            enabling per-TF AUPRC in evaluate.
        footprint_dir: directory of per-cell-type footprint BEDs (gchromvar).
        peaks: consensus peak BED defining the counts matrix rows (gchromvar).
        trait_id: label for the trait being tested (ldsc/gchromvar).
        gwas_n: GWAS sample size, required by susie_rss (finemapping) and by
            LDSC's munge_sumstats.
        extra: any other template value the stage's commands accept, e.g.
            {"ldsc_chroms": "22"} to restrict LDSC to one chromosome. Without
            this several registry placeholders had no caller able to set them.
        submit: submit now (True) or just preview the spec (False).
        ensure_image: pull the container image on the submit host first.
        genome: assembly for FIMO, FASTA, and enrichment matching.
            hg38, hg19, mm39, or mm10. The configured reference is not a selection.
    """
    from .execution_entry import guard_public_execution

    refused = guard_public_execution("run_downstream", stage=stage)
    if refused:
        return refused
    contract = _formal_downstream_contract(stage)
    if isinstance(contract, dict) and (not contract.get("ok") or contract.get("skipped")):
        return contract
    if isinstance(contract, dict):
        argv = contract.get("argv") or {}
        footprint_bed = argv.get("footprint_bed", footprint_bed)
        sumstats = argv.get("sumstats", sumstats)
        peaks = argv.get("peaks", peaks)
        pip_bed = argv.get("pip_bed", pip_bed)
        footprint_dir = argv.get("footprint_dir", footprint_dir)
    if stage not in DOWNSTREAM_STAGES:
        return {"ok": False, "error": f"unknown stage '{stage}'. "
                f"choose from {', '.join(DOCUMENTED_DOWNSTREAM_STAGES)}"}
    build, rejected = _validated_genome(genome, extra)
    if rejected:
        return rejected
    extra = _extra_with_genome(extra, build)
    from .chromosome_gate import check_local_inputs, execution_block
    from .genome_refs import resolve_genome_build

    _down_build, down_fasta, down_sizes = resolve_genome_build(CFG, build)
    down_ref = bool(
        (down_fasta and Path(str(down_fasta)).is_file())
        or (down_sizes and Path(str(down_sizes)).is_file())
        or (down_fasta and Path(str(down_fasta) + ".fai").is_file())
    )
    chrom_report = check_local_inputs(
        genome=build,
        genome_confirmation="confirmed",
        peaks=peaks,
        footprint_bed=footprint_bed,
        fasta=down_fasta,
        chrom_sizes=down_sizes,
        require_reference=down_ref,
    )
    blocked_chrom = execution_block(chrom_report)
    if blocked_chrom:
        blocked_chrom["submitted"] = False
        blocked_chrom["executed"] = False
        return blocked_chrom

    def _with_chromosome(body: dict[str, Any]) -> dict[str, Any]:
        if chrom_report and "chromosome_compatibility" not in body:
            body = {**body, "chromosome_compatibility": chrom_report}
        return body

    blocked = _setup_gate("run_downstream", stage=stage)
    if blocked:
        return _with_chromosome(blocked)
    if stage in {"ldsc", "finemapping", "gchromvar"}:
        guard = _prepare_enrichment_genome(
            submit=submit,
            beds=[footprint_bed, peaks, pip_bed],
            sumstats=[sumstats],
            bed_dirs=[footprint_dir],
            genome=build,
        )
        if not guard.get("ok"):
            return _with_chromosome(guard)
        beds = guard.get("beds") or {}
        stats = guard.get("sumstats") or {}
        footprint_bed = beds.get(footprint_bed or "", footprint_bed)
        peaks = beds.get(peaks or "", peaks)
        pip_bed = beds.get(pip_bed or "", pip_bed)
        footprint_dir = beds.get(footprint_dir or "", footprint_dir)
        sumstats = stats.get(sumstats or "", sumstats)
    else:
        guard = {"lifts": [], "notes": []}
    run_dir = _run_dir(out_name)
    spec = build_downstream_spec(CFG, stage, outdir=run_dir, footprint_bed=footprint_bed,
                                 chip_bed=chip_bed, pip_bed=pip_bed, sumstats=sumstats,
                                 motif_db=motif_db, tf=tf, tf_list=tf_list,
                                 annotations=annotations, footprint_dir=footprint_dir,
                                 peaks=peaks, trait_id=trait_id, gwas_n=gwas_n,
                                 caller=caller, extra=extra, contract=contract if isinstance(contract, dict) else None)
    _attach_enrichment_lift(spec, guard)
    return _with_chromosome(_preview_or_submit_spec(
        stage=stage, run_dir=run_dir, spec=spec,
        submit=submit, ensure_image=ensure_image,
        chromosome_compatibility=chrom_report,
        chromosome_inputs={
            "genome": build,
            "genome_confirmation": "confirmed",
            "peaks": peaks,
            "footprint_bed": footprint_bed,
            "fasta": down_fasta,
            "chrom_sizes": down_sizes,
            "require_reference": down_ref,
        },
    ))


def _prepare_enrichment_genome(
    *,
    submit: bool,
    beds: list[str | None],
    sumstats: list[str | None],
    bed_dirs: list[str | None],
    genome: str | None = None,
) -> dict[str, Any]:
    """Before LDSC, fine-mapping, or g-chromVAR, require the target genome.

    A chromosome-prefix difference is rewritten. An assembly difference is
    lifted only when ``liftover_hg19_hg38_chain`` exists. Otherwise the
    caller gets a request for files that already match. The installed
    reference is not used when ``genome`` was not supplied.
    """
    build, rejected = _validated_genome(genome)
    if rejected:
        return rejected
    if not submit:
        return {"ok": True, "genome": build, "beds": {}, "sumstats": {}, "lifts": [], "notes": []}
    import shlex

    from .enrichment_genome import decide
    from .genome_refs import resolve_genome_build

    _build, fasta, sizes = resolve_genome_build(CFG, build)
    ex = _executor()
    remote_dir = f"{CFG.runs_root.rstrip('/')}/_genome_match"
    remote = f"{remote_dir}/enrichment_genome.py"
    local = Path(__file__).resolve().parent / "enrichment_genome.py"
    made = ex.mkdirs(remote_dir)
    if not made.ok:
        return {"ok": False, "needs_matching_input": True,
                "error": "Could not prepare the genome check on the execution host."}
    written = ex.write_file(remote, local.read_text(encoding="utf-8"))
    if not written.ok:
        return {"ok": False, "needs_matching_input": True,
                "error": "Could not write the genome-check script to the execution host."}
    cmd = [
        "python3", remote,
        "--fai", fasta or "",
        "--chrom-sizes", sizes or "",
        "--chain", CFG.liftover_hg19_hg38_chain or "",
        "--bim-template", CFG.ld_reference_template or "",
    ]
    for bed in beds:
        if bed:
            cmd += ["--bed", bed]
    for directory in bed_dirs:
        if directory:
            cmd += ["--bed-dir", directory]
    for path in sumstats:
        if path:
            cmd += ["--sumstats", path]
    from .execution_entry import AUXILIARY_EFFECT, operation_declaration

    with operation_declaration(AUXILIARY_EFFECT):
        probed = ex.run(" ".join(shlex.quote(part) for part in cmd), timeout=180)
    if not probed.ok:
        return {
            "ok": False,
            "needs_matching_input": True,
            "error": "The genome check could not read the input or the reference. " + (probed.stderr or ""),
        }
    try:
        facts = json.loads(probed.stdout)
    except json.JSONDecodeError:
        return {"ok": False, "needs_matching_input": True,
                "error": "The genome check returned no parseable result."}
    decision = decide(facts, build)
    if not decision.get("ok"):
        return decision
    decision["reference_chroms"] = list(facts.get("reference_chroms") or [])
    decision["sumstats_chroms"] = {
        str(row.get("path") or ""): list(row.get("chroms") or [])
        for row in (facts.get("sumstats") or [])
        if isinstance(row, dict)
    }
    decision["sumstats_scans"] = {
        str(row.get("path") or ""): row.get("chrom_scan") or {"status": "blocked", "reason": "sumstats scan did not run"}
        for row in (facts.get("sumstats") or [])
        if isinstance(row, dict)
    }
    if decision.get("rewrites"):
        spec_path = f"{remote_dir}/rewrites.json"
        ex.write_file(spec_path, json.dumps(decision["rewrites"]))
        from .execution_entry import AUXILIARY_EFFECT, operation_declaration

        with operation_declaration(AUXILIARY_EFFECT):
            ran = ex.run(
                " ".join(shlex.quote(part) for part in
                         ["python3", remote, "--rewrite-json", spec_path]),
                timeout=3600,
            )
        if not ran.ok:
            return {
                "ok": False,
                "needs_matching_input": True,
                "error": "Chromosome names do not match the reference, and rewriting them failed. Provide an interval file that matches."
                         + (ran.stderr or ""),
            }
    return decision


def _attach_enrichment_lift(spec: JobSpec, guard: dict[str, Any]) -> None:
    notes = [note for note in (guard.get("notes") or []) if note not in spec.warnings]
    spec.warnings.extend(notes)
    lifts = guard.get("lifts") or []
    if not lifts or not spec.output_dir:
        return
    from .enrichment_genome import attach_liftover

    script = f"{spec.output_dir.rstrip('/')}/lift_sumstats.py"
    text = (Path(__file__).resolve().parents[1] / "drivers" / "gwas" / "lift_sumstats.py").read_text(encoding="utf-8")
    spec.files[script] = text
    spec.inner_cmd = attach_liftover(spec.inner_cmd, lifts, script)


def _preview_or_submit_spec(
    *,
    stage: str,
    run_dir: str,
    spec: JobSpec,
    submit: bool,
    ensure_image: bool,
    chromosome_inputs: dict[str, Any] | None = None,
    chromosome_compatibility: dict[str, Any] | None = None,
    chromosome_format: dict[str, Any] | None = None,
    chromosome_sumstats: dict[str, Any] | None = None,
    in_workdir: bool = False,
) -> dict[str, Any]:
    """Shared preview / mkdir / write-spec / submit path for downstream tools.

    ``in_workdir`` runs the command in the work directory on the execution
    host. Download stages use it. Compute stages leave it false and submit
    a Slurm job.
    """
    if not submit:
        return {"ok": True, "preview": True, "stage": stage, "run_dir": run_dir,
                "image": spec.image_ref, "inner_cmd": spec.inner_cmd,
                "spec": spec.as_dict(), "warnings": spec.warnings,
                "executes": False, "submitted": False}
    from .operation_auth import effect_refused

    blocked = effect_refused(stage or "preview_or_submit")
    if blocked:
        blocked["run_dir"] = run_dir
        blocked["stage"] = stage
        return blocked
    ex = _executor()
    made = ex.mkdirs(run_dir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout, "run_dir": run_dir}
    for path, content in spec.files.items():
        parent = ex.mkdirs(str(Path(path).parent))
        if not parent.ok:
            return {"ok": False, "error": parent.stderr or parent.stdout, "run_dir": run_dir}
        written = ex.write_file(path, content)
        if not written.ok:
            return {"ok": False, "error": written.stderr or written.stdout, "run_dir": run_dir}
    payload = spec.as_dict()
    if chromosome_compatibility is not None:
        payload["chromosome_compatibility"] = chromosome_compatibility
    if chromosome_inputs is not None:
        payload["chromosome_inputs"] = chromosome_inputs
    if chromosome_format is not None:
        payload["chromosome_format"] = chromosome_format
    if chromosome_sumstats is not None:
        payload["chromosome_sumstats"] = chromosome_sumstats
    written = _write_run_spec(
        ex, run_dir, payload, source="run_downstream", job_stage=stage,
    )
    if not written.ok:
        return {"ok": False, "error": written.stderr or written.stdout, "run_dir": run_dir}
    if in_workdir:
        if ensure_image and spec.image_ref:
            img = ex.ensure_image(spec.image_ref, spec.image_pull)
            from .job_submit import image_blocks_submit

            installing = image_blocks_submit(img)
            if installing:
                installing["run_dir"] = run_dir
                installing["stage"] = stage
                return installing
            if not img.ok:
                return {
                    "ok": False,
                    "error": img.stderr or img.stdout or "container image not available",
                    "run_dir": run_dir,
                    "executed_in": "workdir",
                    "warnings": spec.warnings,
                }
        ran = ex.run(f"cd {shlex.quote(run_dir)} && {spec.inner_cmd}", timeout=7200)
        if not ran.ok:
            return {
                "ok": False,
                "error": (ran.stderr or ran.stdout or "download failed"),
                "run_dir": run_dir,
                "stage": stage,
                "executed_in": "workdir",
                "warnings": spec.warnings,
            }
        return {
            "ok": True,
            "run_dir": run_dir,
            "stage": stage,
            "executed_in": "workdir",
            "scheduler": "none",
            "warnings": spec.warnings,
        }
    if stage in REFERENCE_STAGES:
        submitted = _launch_reference_job(
            ex, run_dir, spec, ensure_image=ensure_image,
        )
    else:
        submitted = submit_job(run_dir=run_dir, ensure_image=ensure_image)
    return ({**submitted, "stage": stage, "warnings": spec.warnings}
            if submitted.get("ok") else {**submitted, "warnings": spec.warnings})


def _launch_reference_job(
    ex: Executor,
    run_dir: str,
    spec: JobSpec,
    *,
    ensure_image: bool,
) -> dict[str, Any]:
    """Start a reference-cache job on the execution host.

    PeakSeq mapdir, FIMO, and the cell TF list are setup. They do not enter
    ``submit_job`` and do not use the caller step's BAM or peaks.
    """
    from .job_submit import image_blocks_submit

    image_note = None
    if ensure_image:
        to_ensure = list(spec.images or [])
        if not to_ensure and spec.image_ref:
            to_ensure = [{"ref": spec.image_ref, "pull": spec.image_pull}]
        notes: list[str] = []
        for im in to_ensure:
            ref = str(im.get("ref") or "")
            if not ref:
                continue
            img = ex.ensure_image(ref, im.get("pull"))
            installing = image_blocks_submit(img)
            if installing:
                installing["run_dir"] = run_dir
                installing["submitted"] = False
                return installing
            if not img.ok:
                return {
                    "ok": False,
                    "submitted": False,
                    "executed": False,
                    "error": (
                        f"container image not available: {ref} "
                        f"({img.stderr or img.stdout})"
                    ),
                    "run_dir": run_dir,
                }
            notes.append(f"{ref}: ok")
        image_note = "; ".join(notes)
    # The caller snapshot is for footprint calling. This job already names
    # its drivers and reference paths.
    ex.host_config = None
    res, job_id = ex.submit(
        run_dir=run_dir,
        job_name=spec.job_name,
        inner_cmd=spec.inner_cmd,
        partition=spec.partition,
        cpus=spec.cpus,
        mem=spec.mem,
        time=spec.time,
        gres=spec.gres,
    )
    if not res.ok or not job_id:
        return {
            "ok": False,
            "submitted": False,
            "executed": False,
            "error": res.stderr or res.stdout,
            "command": res.command,
            "run_dir": run_dir,
        }
    ex.write_file(
        f"{run_dir}/job.json",
        json.dumps({
            "job_id": job_id,
            "submitted_at": time.time(),
            "scheduler": CFG.execution.scheduler,
            "stage": spec.stage,
        }, indent=2),
    )
    ex.chmod_group(run_dir)
    launched = {
        "ok": True,
        "run_dir": run_dir,
        "job_id": job_id,
        "image": image_note,
        "scheduler": CFG.execution.scheduler,
        "warnings": list(spec.warnings),
        "submitted": True,
        "execution_completed": False,
        "scientific_attempt": False,
    }
    inspection = getattr(ex, "chromosome_inspection", None)
    if inspection:
        launched["chromosome_compatibility"] = inspection
    return launched


def _append_gwas_stages(
    stage_specs: list[tuple[str, str, JobSpec]],
    *,
    name: str,
    footprint_bed: str,
    peaks: str | None,
    sumstats: str,
    gwas_n: int | None,
    trait_id: str | None,
    pip_bed: str | None,
    footprint_dir: str | None,
    extra: dict[str, str] | None,
) -> list[str]:
    """Append finemap → ldsc → (optional) gchromvar to a composite DAG.

    Mirrors scbenchmark post-motif GWAS: LDSC on the scored footprint BED; SuSiE
    PIPs then g-chromVAR when a multi-CT footprint_dir (or explicit pip_bed) is
    available. Returns human-readable skip notes.
    """
    notes: list[str] = []
    trait = trait_id or "trait"
    contracts: dict[str, dict[str, Any]] = {}
    formal = False
    for operation in ("finemapping", "ldsc", "gchromvar"):
        binding = _formal_downstream_contract(operation)
        if binding is None:
            break
        formal = True
        if binding.get("skipped"):
            notes.append(f"{operation} is not selected by the frozen plan")
            continue
        if not binding.get("ok"):
            notes.append(str(binding.get("error") or operation))
            continue
        contracts[operation] = binding
    if formal:
        from .execution_entry import _LEASE
        from .task_plan import _ready_step_output, load_plan

        lease = _LEASE.get()
        loaded = load_plan(lease.task_id, manager=lease.manager, revision=lease.plan_revision) if lease is not None else {}
        plan = loaded.get("plan") if isinstance(loaded, dict) and loaded.get("ok") else {}
        output_ids = {"ldsc": "genetic.ldsc_summary", "finemapping": "genetic.pip_bed", "gchromvar": "genetic.gchromvar_tsv"}
        for operation, dirname in (("finemapping", f"{name}_finemap"), ("ldsc", f"{name}_ldsc"), ("gchromvar", f"{name}_gchromvar")):
            if plan and _ready_step_output(plan, output_ids[operation], getattr(lease, "unit_id", None)):
                notes.append(f"{operation} already has a ready artifact")
                continue
            if operation not in contracts:
                notes.append(f"{operation} skipped: not ready in the frozen contract")
                continue
            stage_specs.append((
                operation,
                _run_dir(dirname),
                build_downstream_spec(
                    CFG, operation, outdir=_run_dir(dirname),
                    footprint_bed=footprint_bed, peaks=peaks, sumstats=sumstats,
                    gwas_n=gwas_n, trait_id=trait, pip_bed=pip_bed,
                    footprint_dir=footprint_dir, extra=extra, contract=contracts[operation],
                ),
            ))
        return notes
    finemap_dir = _run_dir(f"{name}_finemap")
    resolved_pip = pip_bed
    if not resolved_pip:
        finemap_spec = build_downstream_spec(
            CFG, "finemapping", outdir=finemap_dir,
            sumstats=sumstats, gwas_n=gwas_n, trait_id=trait, extra=extra)
        stage_specs.append(("finemapping", finemap_dir, finemap_spec))
        resolved_pip = f"{finemap_dir}/pip.bed"
    else:
        notes.append(f"finemapping skipped: using provided pip_bed={resolved_pip}")

    ldsc_dir = _run_dir(f"{name}_ldsc")
    ldsc_spec = build_downstream_spec(
        CFG, "ldsc", outdir=ldsc_dir,
        footprint_bed=footprint_bed, sumstats=sumstats,
        trait_id=trait, gwas_n=gwas_n, extra=extra)
    stage_specs.append(("ldsc", ldsc_dir, ldsc_spec))

    if footprint_dir:
        g_dir = _run_dir(f"{name}_gchromvar")
        g_spec = build_downstream_spec(
            CFG, "gchromvar", outdir=g_dir,
            footprint_dir=footprint_dir, peaks=peaks, pip_bed=resolved_pip,
            trait_id=trait, extra=extra)
        stage_specs.append(("gchromvar", g_dir, g_spec))
    else:
        notes.append(
            "gchromvar skipped: needs footprint_dir with >=2 per-cell-type BEDs "
            "(scbenchmark multi-CT layout). Pass footprint_dir= to enable."
        )
    return notes


@mcp.tool()
@managed_science_tool("genetic")
def run_ldsc(footprint_bed: str, sumstats: str | None = None, out_name: str = "ldsc",
             trait_id: str | None = None, gwas_n: int | None = None,
             ldsc_chroms: str | None = None,
             snp_col: str | None = None, a1_col: str | None = None,
             a2_col: str | None = None, frq_col: str | None = None,
             beta_col: str | None = None, p_col: str | None = None,
             phenotype_table: str | None = None,
             phenotypes: Any = None,
             submit: bool = False, ensure_image: bool = True,
             munged_root: str | None = None,
             genome: str | None = None) -> dict[str, Any]:
    """Partitioned heritability (LDSC) for one footprint BED vs GWAS sumstats.

    Dedicated tool equivalent of ``run_downstream("ldsc", ...)``. Needs the LDSC
    reference bundle from ``references.ldsc_ref_root``. Prefer the motif stage's
    ``footprints_scored.bed`` as ``footprint_bed``.

    One job is one footprint BED and one trait. ``phenotype_table`` submits one
    job per row. Do not run joint multi-annotation LDSC unless the user
    explicitly asks. Parallel jobs share
    ``{runs_root}/gwas_s25/munged_ldsc/<trait_id>.sumstats.gz``
    (``munged_root`` or ``FOOTPRINT_MCP_LDSC_MUNGED_ROOT``) and lock per trait
    so munge runs once. Pass an already munged ``*.sumstats.gz`` to skip munge.

    Args:
        footprint_bed: scored footprint BED (chrom/start/end[/score]).
        sumstats: GWAS summary statistics TSV/TSV.GZ.
        out_name: run directory under runs_root.
        trait_id: trait label written into outputs (default ``trait``).
        gwas_n: GWAS sample size for munge_sumstats when sumstats are raw.
        ldsc_chroms: optional single autosome for a smoke test (e.g. ``\"22\"``).
        snp_col: SNP id column. Default ``ID`` (Vuckovic subset).
        a1_col: effect allele column. Default ``ALT``.
        a2_col: other allele column. Default ``REF``.
        frq_col: allele frequency column. Default ``ALT_FREQ``.
        beta_col: signed effect column. Default ``EFFECT``.
        p_col: p-value column. Default ``P``.
        phenotype_table: TSV/CSV of the user's phenotypes. Columns: ``trait_id``,
            ``sumstats`` (the phenotype data file), ``gwas_n``, and optional
            ``snp_col`` / ``a1_col`` / ``a2_col`` / ``frq_col`` / ``beta_col`` /
            ``p_col``. One LDSC job is submitted per row. Relative paths are
            resolved next to the table.
        phenotypes: phenotypes named in the conversation instead of a file.
            A name list is the table. Include ``sumstats`` on each record
            before LDSC can run.
        submit: submit now or preview the rendered command.
        ensure_image: pull the container image on the submit host first.
        genome: assembly used to match sumstats and select references.
    """
    from .execution_entry import guard_public_execution

    refused = guard_public_execution("run_ldsc", "genetic")
    if refused:
        return refused
    contract = _formal_downstream_contract("ldsc")
    if isinstance(contract, dict) and (not contract.get("ok") or contract.get("skipped")):
        return contract
    if isinstance(contract, dict):
        argv = contract.get("argv") or {}
        footprint_bed = argv.get("footprint_bed", footprint_bed)
        sumstats = argv.get("sumstats", sumstats)
        if phenotype_table or phenotypes not in (None, "", []):
            return {"ok": False, "executes": False, "submit": False, "lifecycle": "BLOCKED", "error": "frozen contract does not accept an extra phenotype table"}
    build, rejected = _validated_genome(genome)
    if rejected:
        return rejected
    blocked = _setup_gate("run_downstream", stage="ldsc")
    if blocked:
        return blocked
    if phenotype_table or phenotypes not in (None, "", []):
        try:
            table_label, pheno_rows = _resolve_phenotype_request(phenotype_table, phenotypes)
        except ValueError as exc:
            return _phenotype_failure(exc, q=None)
        missing = [row["trait_id"] for row in pheno_rows if not row["sumstats"]]
        if missing:
            return {"ok": False, "error": "LDSC needs a sumstats file for each phenotype: "
                    + ", ".join(missing), "phenotype_table": table_label}
        missing_n = [
            row["trait_id"] for row in pheno_rows
            if row.get("gwas_n") is None and gwas_n is None
        ]
        if missing_n:
            return {
                "ok": False,
                "error": "LDSC needs gwas_n for: " + ", ".join(missing_n),
                "phenotype_table": table_label,
                "missing_fields": ["gwas_n"],
            }
        jobs = []
        from .ldsc_scheduling import ldsc_munged_root_param

        munged_root = ldsc_munged_root_param(CFG)
        for i, row in enumerate(pheno_rows):
            label = out_name if len(pheno_rows) == 1 else f"{out_name}_{row['trait_id']}"
            jobs.append(run_ldsc(
                footprint_bed=footprint_bed,
                sumstats=row["sumstats"],
                out_name=label,
                trait_id=row["trait_id"],
                gwas_n=row["gwas_n"] if row["gwas_n"] is not None else gwas_n,
                ldsc_chroms=ldsc_chroms,
                snp_col=row.get("snp_col") or snp_col,
                a1_col=row.get("a1_col") or a1_col,
                a2_col=row.get("a2_col") or a2_col,
                frq_col=row.get("frq_col") or frq_col,
                beta_col=row.get("beta_col") or beta_col,
                p_col=row.get("p_col") or p_col,
                submit=submit,
                ensure_image=ensure_image and i == 0,
                munged_root=munged_root,
                genome=build,
            ))
        return {"ok": all(job.get("ok") for job in jobs),
                "phenotype_table": table_label, "munged_root": munged_root, "jobs": jobs}
    if not sumstats:
        return {"ok": False, "error": "provide sumstats=, phenotype_table=, or phenotypes= for LDSC"}
    guard = _prepare_enrichment_genome(
        submit=submit, beds=[footprint_bed], sumstats=[sumstats], bed_dirs=[],
        genome=build)
    if not guard.get("ok"):
        return guard
    footprint_bed = (guard.get("beds") or {}).get(footprint_bed, footprint_bed)
    sumstats = (guard.get("sumstats") or {}).get(sumstats, sumstats)
    run_dir = _run_dir(out_name)
    from .ldsc_scheduling import ldsc_munged_root_param

    shared_munge = (munged_root or "").strip() or ldsc_munged_root_param(CFG)
    extra = {k: v for k, v in {
        "ldsc_chroms": ldsc_chroms, "snp_col": snp_col, "a1_col": a1_col,
        "a2_col": a2_col, "frq_col": frq_col, "beta_col": beta_col, "p_col": p_col,
        "munged_root": shared_munge,
        "genome": build,
    }.items() if v}
    spec = build_downstream_spec(
        CFG, "ldsc", outdir=run_dir, footprint_bed=footprint_bed,
        sumstats=sumstats, trait_id=trait_id, gwas_n=gwas_n, extra=extra or None,
        contract=contract if isinstance(contract, dict) else None)
    _attach_enrichment_lift(spec, guard)
    return _preview_or_submit_spec(
        stage="ldsc", run_dir=run_dir, spec=spec,
        submit=submit, ensure_image=ensure_image,
        chromosome_inputs={
            "genome": build,
            "genome_confirmation": "confirmed",
            "footprint_bed": footprint_bed,
            "require_reference": False,
        },
    )


def _sumstats_execution_gate(
    guard: dict[str, Any],
    original: str,
    executed: str,
    genome: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Require a complete name scan of the file the caller will read."""
    scan = (guard.get("sumstats_scans") or {}).get(original) or {}
    if executed != original:
        return None, {
            "ok": False,
            "submitted": False,
            "executed": False,
            "error": "the sumstats file the caller will read was not the scanned file",
            "chromosome_format": {"status": "BLOCKED"},
        }
    from .chromosome_gate import _executor_identity, sumstats_rename_block

    blocked = sumstats_rename_block(
        list(scan.get("chroms") or []),
        list(guard.get("reference_chroms") or []),
        genome=genome,
        scan_status=str(scan.get("status") or "blocked"),
        scan_reason=str(scan.get("reason") or ""),
    )
    if blocked:
        return None, blocked
    return {
        "status": "complete",
        "source_path": executed,
        "executor_id": _executor_identity(_executor()) or "local",
        "chroms": list(scan.get("chroms") or []),
        "rows": scan.get("rows"),
        "mapping": {},
        "reference_identity": str(genome or ""),
    }, None


@mcp.tool()
@managed_science_tool("genetic")
def run_finemapping(sumstats: str, out_name: str, gwas_n: int,
                    trait_id: str | None = None,
                    submit: bool = False, ensure_image: bool = True,
                    genome: str | None = None) -> dict[str, Any]:
    """SuSiE fine-mapping → ``pip.bed`` for g-chromVAR.

    Dedicated tool equivalent of ``run_downstream("finemapping", ...)``. Needs
    ``references.ld_reference_template`` (``{chr}`` = 1..22) and the GWAS N.

    Args:
        sumstats: GWAS summary statistics.
        out_name: run directory under runs_root (writes ``pip.bed``).
        gwas_n: GWAS sample size required by susie_rss.
        trait_id: optional trait label.
        submit: submit now or preview.
        ensure_image: pull the container image first.
        genome: assembly used to match sumstats and select the LD reference.
    """
    from .execution_entry import guard_public_execution

    refused = guard_public_execution("run_finemapping", "genetic")
    if refused:
        return refused
    contract = _formal_downstream_contract("finemapping")
    if isinstance(contract, dict) and (not contract.get("ok") or contract.get("skipped")):
        return contract
    if isinstance(contract, dict):
        sumstats = (contract.get("argv") or {}).get("sumstats", sumstats)
    build, rejected = _validated_genome(genome)
    if rejected:
        return rejected
    blocked = _setup_gate("run_downstream", stage="finemapping")
    if blocked:
        return blocked
    guard = _prepare_enrichment_genome(
        submit=submit, beds=[], sumstats=[sumstats], bed_dirs=[], genome=build)
    if not guard.get("ok"):
        return guard
    original_sumstats = sumstats
    sumstats = (guard.get("sumstats") or {}).get(sumstats, sumstats)
    scan_record = None
    if submit:
        scan_record, blocked_names = _sumstats_execution_gate(guard, original_sumstats, sumstats, build)
        if blocked_names:
            return blocked_names
    run_dir = _run_dir(out_name)
    spec = build_downstream_spec(
        CFG, "finemapping", outdir=run_dir, sumstats=sumstats,
        gwas_n=gwas_n, trait_id=trait_id, extra={"genome": build},
        contract=contract if isinstance(contract, dict) else None)
    _attach_enrichment_lift(spec, guard)
    result = _preview_or_submit_spec(
        stage="finemapping", run_dir=run_dir, spec=spec,
        submit=submit, ensure_image=ensure_image,
        chromosome_inputs=None if scan_record is None else {
            "sumstats": sumstats, "genome": build, "require_reference": False,
        },
        chromosome_sumstats=scan_record)
    if result.get("ok"):
        result["pip_bed"] = f"{run_dir}/pip.bed"
    return result


def _run_gchromvar_table(*, footprint_dir: str, peaks: str, out_name: str,
                        counts_rds: str | None, phenotype_table: str,
                        rows: list[dict[str, Any]],
                        gwas_n: int | None, submit: bool, ensure_image: bool,
                        genome: str) -> dict[str, Any]:
    """One g-chromVAR job per phenotype row."""
    jobs: list[dict[str, Any]] = []
    for i, row in enumerate(rows):
        label = out_name if len(rows) == 1 else f"{out_name}_{row['trait_id']}"
        sample_n = row["gwas_n"] if row["gwas_n"] is not None else gwas_n
        if row["pip_bed"]:
            jobs.append(run_gchromvar(
                footprint_dir=footprint_dir, peaks=peaks, pip_bed=row["pip_bed"],
                out_name=label, trait_id=row["trait_id"], counts_rds=counts_rds,
                submit=submit, ensure_image=ensure_image and i == 0,
                genome=genome))
            continue
        if not row["sumstats"] or sample_n is None:
            return {"ok": False, "error": (
                f"{row['trait_id']} needs phenotype data: pip_bed, or sumstats with gwas_n"
            ), "phenotype_table": phenotype_table, "jobs": jobs}
        jobs.append(_gchromvar_after_finemap(
            footprint_dir=footprint_dir, peaks=peaks, sumstats=row["sumstats"],
            out_name=label, trait_id=row["trait_id"], gwas_n=int(sample_n),
            counts_rds=counts_rds, submit=submit, ensure_image=ensure_image and i == 0,
            genome=genome))
    return {"ok": all(job.get("ok") for job in jobs),
            "phenotype_table": phenotype_table, "jobs": jobs}


def _gchromvar_after_finemap(*, footprint_dir: str, peaks: str, sumstats: str,
                             out_name: str, trait_id: str, gwas_n: int,
                             counts_rds: str | None, submit: bool,
                             ensure_image: bool, genome: str) -> dict[str, Any]:
    """Fine-map the user's sumstats, then run g-chromVAR on that PIP."""
    guard = _prepare_enrichment_genome(
        submit=submit, beds=[peaks], sumstats=[sumstats], bed_dirs=[footprint_dir],
        genome=genome)
    if not guard.get("ok"):
        return guard
    beds = guard.get("beds") or {}
    stats = guard.get("sumstats") or {}
    peaks = beds.get(peaks, peaks)
    footprint_dir = beds.get(footprint_dir, footprint_dir)
    original_sumstats = sumstats
    sumstats = stats.get(sumstats, sumstats)
    scan_record = None
    if submit:
        scan_record, blocked_names = _sumstats_execution_gate(guard, original_sumstats, sumstats, genome)
        if blocked_names:
            return blocked_names
    finemap_dir = _run_dir(f"{out_name}_finemap")
    pip = f"{finemap_dir}/pip.bed"
    finemap = build_downstream_spec(
        CFG, "finemapping", outdir=finemap_dir,
        sumstats=sumstats, gwas_n=gwas_n, trait_id=trait_id,
        extra={"genome": genome})
    gchrom = build_downstream_spec(
        CFG, "gchromvar", outdir=_run_dir(f"{out_name}_gchromvar"),
        footprint_dir=footprint_dir, peaks=peaks, pip_bed=pip,
        trait_id=trait_id, extra={"counts_rds": counts_rds or "", "genome": genome})
    _attach_enrichment_lift(finemap, guard)
    workflow = _sequential_workflow(out_name, [("finemapping", finemap), ("gchromvar", gchrom)])
    result = _preview_or_submit_spec(
        stage="gchromvar", run_dir=finemap_dir, spec=workflow,
        submit=submit, ensure_image=ensure_image,
        chromosome_inputs=None if scan_record is None else {
            "sumstats": sumstats, "peaks": peaks, "genome": genome, "require_reference": False,
        },
        chromosome_sumstats=scan_record)
    if result.get("ok"):
        result["trait_id"] = trait_id
        result["sumstats"] = sumstats
        result["pip_bed"] = pip
    return result


@mcp.tool()
@managed_science_tool("genetic")
def run_gchromvar(footprint_dir: str, peaks: str, pip_bed: str | None = None,
                  out_name: str = "gchromvar",
                  trait_id: str | None = None, counts_rds: str | None = None,
                  phenotype_table: str | None = None,
                  phenotypes: Any = None,
                  gwas_n: int | None = None,
                  submit: bool = False, ensure_image: bool = True,
                  genome: str | None = None) -> dict[str, Any]:
    """g-chromVAR trait enrichment across cell types (needs SuSiE PIP BED).

    Dedicated tool equivalent of ``run_downstream("gchromvar", ...)``.
    ``footprint_dir`` must contain ≥2 BED files (one per cell type; basename =
    cell-type name). Produce ``pip_bed`` with ``run_finemapping`` first.

    Args:
        footprint_dir: directory of per-cell-type footprint BEDs.
        peaks: consensus peak BED for the counts matrix rows.
        pip_bed: SuSiE PIP BED from ``run_finemapping``.
        out_name: run directory under runs_root.
        trait_id: trait label.
        counts_rds: existing cell-type counts RDS. Empty rebuilds it.
        phenotype_table: TSV/CSV of the user's phenotypes. Each row needs
            ``trait_id`` and phenotype data: ``pip_bed`` when fine-mapping is
            already done, or ``sumstats`` plus ``gwas_n`` so fine-mapping runs
            before g-chromVAR. Relative paths resolve next to the table.
        phenotypes: phenotypes named in the conversation instead of a file.
        gwas_n: sample size used when a table row has sumstats but no ``gwas_n``.
        submit: submit now or preview.
        ensure_image: pull the container image first.
        genome: assembly for the FASTA used to build counts and match peaks.
    """
    from .execution_entry import guard_public_execution

    refused = guard_public_execution("run_gchromvar", "genetic")
    if refused:
        return refused
    contract = _formal_downstream_contract("gchromvar")
    if isinstance(contract, dict) and (not contract.get("ok") or contract.get("skipped")):
        return contract
    if isinstance(contract, dict):
        argv = contract.get("argv") or {}
        footprint_dir = argv.get("footprint_dir", footprint_dir)
        peaks = argv.get("peaks", peaks)
        pip_bed = argv.get("pip_bed", pip_bed)
        if phenotype_table or phenotypes not in (None, "", []):
            return {"ok": False, "executes": False, "submit": False, "lifecycle": "BLOCKED", "error": "frozen contract does not accept an extra phenotype table"}
    build, rejected = _validated_genome(genome)
    if rejected:
        return rejected
    blocked = _setup_gate("run_downstream", stage="gchromvar")
    if blocked:
        return blocked
    if phenotype_table or phenotypes not in (None, "", []):
        try:
            table_label, pheno_rows = _resolve_phenotype_request(phenotype_table, phenotypes)
        except ValueError as exc:
            return _phenotype_failure(exc, q=None)
        return _run_gchromvar_table(
            footprint_dir=footprint_dir, peaks=peaks, out_name=out_name,
            counts_rds=counts_rds, phenotype_table=table_label, rows=pheno_rows,
            gwas_n=gwas_n, submit=submit, ensure_image=ensure_image, genome=build)
    if not pip_bed:
        return {"ok": False, "error": "provide pip_bed= or phenotype_table= for g-chromVAR"}
    guard = _prepare_enrichment_genome(
        submit=submit, beds=[peaks, pip_bed], sumstats=[], bed_dirs=[footprint_dir],
        genome=build)
    if not guard.get("ok"):
        return guard
    beds = guard.get("beds") or {}
    peaks = beds.get(peaks, peaks)
    pip_bed = beds.get(pip_bed, pip_bed)
    footprint_dir = beds.get(footprint_dir, footprint_dir)
    run_dir = _run_dir(out_name)
    adapted = _harmonize_interval_inputs(
        run_dir, {"peaks": peaks, "pip_bed": pip_bed}, caller="gchromvar", genome=build,
    )
    if adapted.get("status") == "BLOCKED":
        adapted["run_dir"] = run_dir
        return adapted
    peaks = adapted.get("outputs", {}).get("peaks", peaks)
    pip_bed = adapted.get("outputs", {}).get("pip_bed", pip_bed)
    spec = build_downstream_spec(
        CFG, "gchromvar", outdir=run_dir, footprint_dir=footprint_dir,
        peaks=peaks, pip_bed=pip_bed,         trait_id=trait_id,
        extra={"counts_rds": counts_rds or "", "genome": build},
        contract=contract if isinstance(contract, dict) else None)
    _attach_enrichment_lift(spec, guard)
    return _preview_or_submit_spec(
        stage="gchromvar", run_dir=run_dir, spec=spec,
        submit=submit, ensure_image=ensure_image,
        chromosome_inputs={
            "genome": build,
            "genome_confirmation": "confirmed",
            "peaks": peaks,
            "footprint_bed": pip_bed,
            "require_reference": False,
        },
        chromosome_format=adapted,
    )


@mcp.tool()
@auxiliary_tool("setup")
def build_peakseq_mapdir(readlen: int, out_name: str = "setup_peakseq",
                         mapdir: str | None = None,
                         assemseqdir: str | None = None,
                         keep_work: bool = False,
                         submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Build PeakSeq mappability for DNase2TF in the reference cache.

    If ``assemseqdir`` has no ``chr1.fa``, the shared genome FASTA is split first.
    If ``mapdir/peakseq_mappability_readlen_<N>.ok`` already exists, PeakSeq is
    not rebuilt. The default directories are the installed reference cache, not a
    task genome, under ``{runs_root}/resources``.

    Args:
        readlen: sequencing read length = PeakSeq merlen. Must match the BAMs
            you will footprint.
        out_name: job log/spec directory under runs_root (artifacts go to mapdir).
            Default ``setup_peakseq``.
        mapdir: output mappability dir (default ``references.mapdir``).
        assemseqdir: per-chr FASTA dir (default ``references.assemseqdir``).
        keep_work: keep the intermediate ``peakseq_mer<N>_build`` work dir.
        submit: launch the reference job on the execution host, or preview.
            This stays a setup task: it does not call ``submit_job`` and does
            not use the caller BAM or peaks.
        ensure_image: pull ``dnase2tf.sif`` on the execution host first.
    """
    blocked = _setup_gate("build_peakseq_mapdir")
    if blocked:
        return blocked
    run_dir = _run_dir(out_name)
    spec = build_reference_spec(
        CFG, "peakseq_mapdir", outdir=run_dir, mapdir=mapdir,
        assemseqdir=assemseqdir, readlen=readlen, keep_work=keep_work)
    result = _preview_or_submit_spec(
        stage="peakseq_mapdir", run_dir=run_dir, spec=spec,
        submit=submit, ensure_image=ensure_image)
    if result.get("ok"):
        result["mapdir"] = mapdir or CFG.mapdir
        result["readlen"] = int(readlen)
        result["ok_marker"] = (
            f"{result['mapdir']}/peakseq_mappability_readlen_{int(readlen)}.ok"
            if result.get("mapdir") else None)
    return result


@mcp.tool()
@auxiliary_tool("setup")
def ensure_hint_rgtdata(out_name: str = "setup_hint_rgtdata", rgtdata: str | None = None,
                        organism: str | None = None,
                        fetch_genome: bool = True,
                        submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Download RGT-HINT ``rgtdata`` and point later RGT-HINT calls at that directory.

    Environment setup must download this tree. Pass ``rgtdata`` to choose the
    directory; the default is ``{runs_root}/resources/rgtdata``. The download
    runs in that directory on the execution host and does not submit a Slurm
    job. When it finishes, that directory is written into
    ``references.rgtdata`` and is the path RGT-HINT calls use. Leave
    ``fetch_genome`` on unless the organism FASTA is already in the directory.
    The download needs a network.

    Args:
        out_name: job log/spec directory under runs_root. Default ``setup_hint_rgtdata``.
        rgtdata: directory to download into, and the path RGT-HINT will call.
        organism: genome key for setupGenomicData. Required; an omitted build is not taken from the config.
        fetch_genome: download the organism genome (default).
        submit: run the download in the work directory, or preview. A finished
            run records the call path. This does not submit Slurm.
        ensure_image: pull ``hint.sif`` on the execution host first.
    """
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    blocked = _setup_gate("ensure_hint_rgtdata")
    if blocked:
        return blocked
    org = explicit_genome_build(organism)
    if not org:
        return genome_clarification_needed()
    run_dir = _run_dir(out_name)
    spec = build_reference_spec(
        CFG, "hint_rgtdata", outdir=run_dir, rgtdata=rgtdata,
        organism=org, fetch_genome=fetch_genome)
    result = _preview_or_submit_spec(
        stage="hint_rgtdata", run_dir=run_dir, spec=spec,
        submit=submit, ensure_image=ensure_image, in_workdir=True)
    if result.get("ok"):
        root = rgtdata or CFG.rgtdata
        result["rgtdata"] = root
        result["call_path"] = root
        result["organism"] = org
        result["genome_fa"] = f"{root}/{org}/genome_{org}.fa" if root else None
        result["fetch_genome"] = bool(fetch_genome)
        result["recorded"] = False
        if submit and root:
            write_reference_path("rgtdata", root)
            CFG.rgtdata = root
            asset = CFG.reference_assets.setdefault("rgtdata", {})
            asset["path"] = root
            result["recorded"] = True
            result["config_file"] = str(CFG.config_path or "")
            result["note"] = (
                f"rgtdata downloads to {root}. This conversation's config file is "
                f"{CFG.config_path} on this host, outside the YETI-MCP checkout. "
                "Pass it as execution.config_file. config/config.yaml was not changed."
            )
        else:
            result["note"] = (
                f"Environment setup downloads rgtdata to {root}. "
                "Running this download writes that path into a new config file "
                "on this host for this conversation."
            )
        if not fetch_genome:
            result.setdefault("warnings", [])
            # already warned via spec; keep a short must-prestage note in the payload
            if not any("must-prestage" in str(w).lower() or "fetch_genome" in str(w)
                       for w in result.get("warnings", [])):
                result["warnings"] = list(result.get("warnings") or []) + [
                    "If genome FASTA is missing on an offline node, must-prestage "
                    "rgtdata or re-run with fetch_genome=true on a networked host."]
    return result


@mcp.tool()
@auxiliary_tool("setup")
def ensure_scprinter_cache(out_name: str = "scprinter_cache",
                           cache: str | None = None,
                           genome_fasta: str | None = None,
                           fetch: bool = True,
                           submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Top-up the scPrinter cache when a few core files are missing (not greenfield).

    For an **empty** cache or missing FASTA/GFF **indexes** (``.decomp`` / GFF DB),
    use ``bootstrap_scprinter_offline_cache`` instead — see
    ``docs/scprinter_cold_start_orchestration.md`` in this repo.

    This fills the installed scPrinter cache. It does not select a task genome.
    The default directory is ``references.scprinter_data``
    (``{runs_root}/resources/scprinter_cache``). A complete cache is left
    unchanged. Otherwise the shared genome FASTA is gzipped into the cache,
    GENCODE v41 GFF3 and ``hg38_bias_v2.h5`` are downloaded, and the model
    weights are linked from the scPrinter install. Downloads need a network.

    Args:
        out_name: job log/spec directory under runs_root.
        cache: target directory (default ``references.scprinter_data``).
        genome_fasta: shared reference FASTA (default config).
        fetch: download GFF3 and the bias model when they are missing.
        submit: run the download in the work directory, or preview. This does
            not submit Slurm.
        ensure_image: pull the scPrinter image on the execution host first.
    """
    blocked = _setup_gate("ensure_scprinter_cache")
    if blocked:
        return blocked
    run_dir = _run_dir(out_name)
    extra: dict[str, str] = {}
    if genome_fasta:
        extra["genome_fasta"] = genome_fasta
    if cache:
        extra["scprinter_data"] = cache
    spec = build_reference_spec(
        CFG, "scprinter_cache", outdir=run_dir,
        fetch_genome=fetch, extra=extra or None)
    result = _preview_or_submit_spec(
        stage="scprinter_cache", run_dir=run_dir, spec=spec,
        submit=submit, ensure_image=ensure_image, in_workdir=True)
    if result.get("ok"):
        result["scprinter_data"] = cache or CFG.scprinter_data
        result["fetch"] = bool(fetch)
    return result


@mcp.tool()
@auxiliary_tool("setup")
def bootstrap_scprinter_offline_cache(
    out_name: str = "scprinter_offline_bootstrap",
    cache: str | None = None,
    skip_download: bool = False,
    skip_index: bool = False,
    force: bool = False,
    submit: bool = False,
    ensure_image: bool = True,
) -> dict[str, Any]:
    """MCP Footprint Agent: cold-start scPrinter offline cache (greenfield).

    Orchestration (see ``docs/scprinter_cold_start_orchestration.md``):
    ``check_images`` → this tool (``submit=True`` runs in the work directory)
    → ``check_run_readiness(caller='scPrinter')`` → ``prepare_run``.

    Runs offline bootstrap: Zenodo/EBI downloads, pooch extras (JASPAR,
    v2 models, CisBP FigR), files from ``/root/.cache/scprinter`` in the image,
    and indexed FASTA/GFF sidecars (``.decomp`` / GFF DB).

    Prerequisites on the exec host: outbound network, Apptainer, and ``scprinter.sif``
    under ``execution.containers_dir`` (not installed by this tool). Does not copy
    an existing cluster cache unless the user points ``cache`` at that path after
    bootstrap completes elsewhere.

    Args:
        out_name: job log directory under ``runs_root``.
        cache: target ``scprinter_cache`` directory (default ``references.scprinter_data``).
        skip_download: set ``SKIP_DOWNLOAD=1`` (layout/seed/index/verify only).
        skip_index: set ``SKIP_INDEX=1`` (skip GFF DB build).
        force: set ``FORCE_REBUILD=1`` even when the cache looks complete.
        submit: run the download in the work directory, or preview. This does
            not submit Slurm.
        ensure_image: pull/verify the scPrinter image on the execution host first.
    """
    blocked = _setup_gate("bootstrap_scprinter_offline_cache")
    if blocked:
        return blocked
    run_dir = _run_dir(out_name)
    extra: dict[str, str] = {
        "skip_download": "1" if skip_download else "0",
        "skip_index": "1" if skip_index else "0",
        "force": "1" if force else "0",
    }
    if cache:
        extra["scprinter_data"] = cache
    spec = build_reference_spec(
        CFG, "scprinter_offline_bootstrap", outdir=run_dir, extra=extra or None,
    )
    result = _preview_or_submit_spec(
        stage="scprinter_offline_bootstrap", run_dir=run_dir, spec=spec,
        submit=submit, ensure_image=ensure_image, in_workdir=True,
    )
    if result.get("ok"):
        result["scprinter_data"] = cache or CFG.scprinter_data
        result["skip_download"] = bool(skip_download)
        result["skip_index"] = bool(skip_index)
        result["force"] = bool(force)
    return result


@mcp.tool()
@auxiliary_tool("setup")
def ensure_fimo(out_name: str = "setup_fimo", fimo_root: str | None = None,
                genome: str | None = None,
                genome_fasta: str | None = None,
                motif_db: str | None = None,
                thresh: str = "1e-4",
                submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Scan the reference genome when the FIMO tree is missing.

    If ``fimo_root`` already contains a ``fimo.tsv``, the job leaves it unchanged.
    Otherwise it runs FIMO on ``genome_fasta`` with the MEME motif file at
    ``thresh`` (default ``1e-4``, the jaspar2026_1e-4 tree) and writes
    ``<TF>/<accession>/fimo.tsv``. A full motif library is a large scan.
    The job log directory defaults to ``setup_fimo`` under ``runs/units/``.
    """
    from .genome_refs import explicit_genome_build, genome_clarification_needed, resolve_genome_build

    blocked = _setup_gate("ensure_fimo")
    if blocked:
        return blocked
    build = explicit_genome_build(genome)
    if not build:
        return genome_clarification_needed()
    run_dir = _run_dir(out_name)
    extra: dict[str, str] = {"fimo_thresh": thresh or "1e-4", "genome": build}
    if fimo_root:
        extra["fimo_root"] = fimo_root
    _resolved, default_fa, _sizes = resolve_genome_build(CFG, build)
    if genome_fasta:
        extra["genome_fasta"] = genome_fasta
    else:
        extra["genome_fasta"] = default_fa
    if motif_db:
        extra["motif_db_meme"] = motif_db
    spec = build_reference_spec(CFG, "fimo_scan", outdir=run_dir, extra=extra)
    result = _preview_or_submit_spec(
        stage="fimo_scan", run_dir=run_dir, spec=spec,
        submit=submit, ensure_image=ensure_image)
    if result.get("ok"):
        result["fimo_root"] = fimo_root or CFG.fimo_root
        result["thresh"] = thresh or "1e-4"
        result["genome_build"] = _resolved
        result["genome_fasta"] = extra.get("genome_fasta") or ""
        result["motif_db"] = motif_db or CFG.motif_db_meme
    return result


@mcp.tool()
@auxiliary_tool("setup")
def ensure_cell_tf_list(cell_line: str, out_name: str = "cell_tf_list",
                        chip_bed: str | None = None,
                        motif_db: str | None = None,
                        fimo_root: str | None = None,
                        cache_dir: str | None = None,
                        submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Write a cell-line TF list from ChIP column 4 intersect motif names.

    Uses ``references.tf_list_by_cell_line`` when that file already exists.
    Otherwise writes ``{work_dir}/resources/tf_lists/<cell_line>.txt``.
    Pass an absolute ``cache_dir`` to write outside that directory.
    Does not read or write ``TRACE/tf_list.txt``.
    """
    blocked = _setup_gate("ensure_cell_tf_list")
    if blocked:
        return blocked
    cell = (cell_line or "").strip()
    if not cell:
        return {"ok": False, "error": "cell_line is required"}
    by_cell = CFG.tf_list_by_cell_line or {}
    existing = ""
    for key in (cell, cell.upper(), cell.split("_")[0], cell.split("_")[0].upper()):
        if by_cell.get(key) and Path(by_cell[key]).is_file():
            existing = str(by_cell[key])
            break
    if existing:
        return {"ok": True, "generated": False, "tf_list": existing, "cell_line": cell,
                "note": "Using the cell-line list already in the repository."}
    chip = chip_bed or ""
    chip_map = CFG.chip_bed_map or {}
    if not chip:
        for key in (cell, cell.upper(), cell.split("_")[0]):
            if chip_map.get(key):
                chip = str(chip_map[key])
                break
    if not chip:
        return {"ok": False, "error": f"no ChIP BED for {cell}", "cell_line": cell}
    from .workspace_roots import REL_RESOURCES, fixed_or_external

    named_cache = str(cache_dir or "").strip()
    if named_cache:
        placed = fixed_or_external("", REL_RESOURCES, external=named_cache)
        if not placed.get("ok"):
            return {**placed, "cell_line": cell}
        base = str(placed["path"])
    else:
        cache = str(CFG.reference_cache_dir or "").rstrip("/")
        if cache:
            base = cache
        else:
            placed = fixed_or_external(str(CFG.runs_root or ""), REL_RESOURCES)
            if not placed.get("ok"):
                return {**placed, "cell_line": cell}
            base = str(placed["path"])
    out = f"{base}/tf_lists/{cell}.txt"
    extra = {
        "chip_bed": chip,
        "tf_list": out,
        "sample": cell,
        "motif_db_meme": motif_db or CFG.motif_db_meme,
        "fimo_root": fimo_root or CFG.fimo_root,
    }
    run_dir = _run_dir(out_name)
    spec = build_reference_spec(CFG, "cell_tf_list", outdir=run_dir, extra=extra)
    result = _preview_or_submit_spec(
        stage="cell_tf_list", run_dir=run_dir, spec=spec,
        submit=submit, ensure_image=ensure_image)
    if result.get("ok"):
        result["generated"] = True
        result["tf_list"] = out
        result["cell_line"] = cell
        result["chip_bed"] = chip
    return result


@mcp.tool()
@managed_science_tool("genetic")
def run_gwas(footprint_bed: str, sumstats: str | None = None, out_name: str = "gwas",
             gwas_n: int | None = None, trait_id: str | None = None,
             peaks: str | None = None, pip_bed: str | None = None,
             footprint_dir: str | None = None, ldsc_chroms: str | None = None,
             snp_col: str | None = None, a1_col: str | None = None,
             a2_col: str | None = None, frq_col: str | None = None,
             beta_col: str | None = None, p_col: str | None = None,
             phenotype_table: str | None = None,
             phenotypes: Any = None,
             submit: bool = False, ensure_image: bool = True,
             genome: str | None = None) -> dict[str, Any]:
    """scbenchmark-style GWAS DAG: finemapping → LDSC → optional g-chromVAR.

    One composite job (same failure-aware chaining as ``benchmark_caller``):
      1. finemapping (skipped if ``pip_bed`` is already provided)
      2. ldsc on ``footprint_bed`` (prefer ``footprints_scored.bed``)
      3. gchromvar only when ``footprint_dir`` has ≥2 cell-type BEDs

    Prefer the dedicated ``run_ldsc`` / ``run_finemapping`` / ``run_gchromvar``
    tools when you only need one stage.

    Args:
        footprint_bed: scored footprint BED for LDSC.
        sumstats: GWAS summary statistics.
        out_name: base name; stages write ``{out_name}_finemap``, ``_ldsc``, ``_gchromvar``.
        gwas_n: GWAS sample size (required for finemapping / raw sumstats munge).
        trait_id: trait label.
        peaks: consensus peaks (required for gchromvar when enabled).
        pip_bed: existing SuSiE PIP BED; skips finemapping when set.
        footprint_dir: multi-CT footprint directory enabling g-chromVAR.
        ldsc_chroms: optional single chromosome smoke test for LDSC.
        phenotype_table: user phenotype TSV/CSV (``trait_id``, ``sumstats``,
            ``gwas_n``, optional ``pip_bed``). One composite job per row.
        phenotypes: phenotypes named in the conversation instead of a file.
        submit: submit the composite job or preview.
        ensure_image: pull images on the submit host first.
        genome: assembly for fine-mapping, LDSC matching, and g-chromVAR.
    """
    from .execution_entry import guard_public_execution

    refused = guard_public_execution("run_gwas", "genetic")
    if refused:
        return refused
    build, rejected = _validated_genome(genome)
    if rejected:
        return rejected
    blocked = _setup_gate("submit_job")
    if blocked:
        return blocked
    if _formal_downstream_contract("ldsc") is not None and (phenotype_table or phenotypes not in (None, "", [])):
        return {"ok": False, "executes": False, "submit": False, "lifecycle": "BLOCKED", "error": "frozen contract does not accept an extra phenotype table"}
    if phenotype_table or phenotypes not in (None, "", []):
        try:
            table_label, pheno_rows = _resolve_phenotype_request(phenotype_table, phenotypes)
        except ValueError as exc:
            return _phenotype_failure(exc, q=None)
        jobs = []
        for i, row in enumerate(pheno_rows):
            if not row["sumstats"]:
                return {"ok": False, "error": f"{row['trait_id']} needs a sumstats file",
                        "phenotype_table": table_label}
            sample_n = row["gwas_n"] if row["gwas_n"] is not None else gwas_n
            if not (row.get("pip_bed") or pip_bed) and sample_n is None:
                return {
                    "ok": False,
                    "error": f"{row['trait_id']} needs gwas_n when pip_bed is not provided",
                    "phenotype_table": table_label,
                    "missing_fields": ["gwas_n"],
                }
            label = out_name if len(pheno_rows) == 1 else f"{out_name}_{row['trait_id']}"
            jobs.append(run_gwas(
                footprint_bed=footprint_bed,
                sumstats=row["sumstats"],
                out_name=label,
                gwas_n=sample_n,
                trait_id=row["trait_id"],
                peaks=peaks,
                pip_bed=row["pip_bed"] or pip_bed,
                footprint_dir=footprint_dir,
                ldsc_chroms=ldsc_chroms,
                snp_col=row.get("snp_col") or snp_col,
                a1_col=row.get("a1_col") or a1_col,
                a2_col=row.get("a2_col") or a2_col,
                frq_col=row.get("frq_col") or frq_col,
                beta_col=row.get("beta_col") or beta_col,
                p_col=row.get("p_col") or p_col,
                submit=submit,
                ensure_image=ensure_image and i == 0,
                genome=build,
            ))
        return {"ok": all(job.get("ok") for job in jobs),
                "phenotype_table": table_label, "jobs": jobs}
    planned = current_request_plan()
    if planned and not planned.get("open"):
        stages = set(planned.get("stages") or [])
        if not stages & {"ldsc", "gchromvar", "finemapping"}:
            return {
                "ok": False,
                "error": "The confirmed paths do not include GWAS",
                "stages": sorted(stages),
            }
    if not sumstats:
        return {"ok": False, "error": "sumstats is required"}
    if not footprint_bed:
        return {"ok": False, "error": "footprint_bed is required"}
    if not pip_bed and gwas_n is None:
        return {"ok": False, "error": "gwas_n is required when pip_bed is not provided "
                "(SuSiE / munge_sumstats need the GWAS sample size)"}

    guard = _prepare_enrichment_genome(
        submit=submit,
        beds=[footprint_bed, peaks, pip_bed],
        sumstats=[sumstats],
        bed_dirs=[footprint_dir],
        genome=build,
    )
    if not guard.get("ok"):
        return guard
    beds = guard.get("beds") or {}
    stats = guard.get("sumstats") or {}
    footprint_bed = beds.get(footprint_bed, footprint_bed)
    peaks = beds.get(peaks or "", peaks)
    pip_bed = beds.get(pip_bed or "", pip_bed)
    footprint_dir = beds.get(footprint_dir or "", footprint_dir)
    sumstats = stats.get(sumstats, sumstats)

    name = out_name
    stage_specs: list[tuple[str, str, JobSpec]] = []
    columns = {key: value for key, value in {
        "ldsc_chroms": ldsc_chroms, "snp_col": snp_col, "a1_col": a1_col,
        "a2_col": a2_col, "frq_col": frq_col, "beta_col": beta_col, "p_col": p_col,
    }.items() if value}
    extra = _extra_with_genome(columns or None, build)
    notes = _append_gwas_stages(
        stage_specs, name=name, footprint_bed=footprint_bed, peaks=peaks,
        sumstats=sumstats, gwas_n=gwas_n, trait_id=trait_id, pip_bed=pip_bed,
        footprint_dir=footprint_dir, extra=extra)
    if not stage_specs:
        return {"ok": False, "error": "no GWAS stages to run", "notes": notes}
    for _label, _rd, spec in stage_specs:
        _attach_enrichment_lift(spec, guard)

    workflow = _sequential_workflow(name, [(label, spec) for label, _d, spec in stage_specs])
    root = _run_dir(name)
    res: dict[str, Any] = {
        "ok": True, "out_name": name, "run_dir": root, "notes": notes,
        "stages": [{"stage": label, "run_dir": rd, "spec": spec.as_dict(),
                    "warnings": spec.warnings}
                   for label, rd, spec in stage_specs],
        "workflow": workflow.as_dict(),
    }
    if any(label == "finemapping" for label, _d, _s in stage_specs):
        res["pip_bed"] = f"{_run_dir(f'{name}_finemap')}/pip.bed"
    elif pip_bed:
        res["pip_bed"] = pip_bed

    if not submit:
        res["preview"] = True
        return res

    ex = _executor()
    made = ex.mkdirs(root)
    if not made.ok:
        return {**res, "ok": False, "error": made.stderr or made.stdout}
    for label, run_dir, spec in stage_specs:
        made = ex.mkdirs(run_dir)
        if not made.ok:
            return {**res, "ok": False, "error": f"could not create {run_dir}: {made.stderr}"}
        stage_written = _write_run_spec(
            ex, run_dir, spec.as_dict(), source="run_gwas_stage", job_stage=label,
        )
        if not stage_written.ok:
            return {**res, "ok": False, "error": stage_written.stderr or stage_written.stdout}
        for path, content in spec.files.items():
            ex.mkdirs(str(Path(path).parent))
            ex.write_file(path, content)
    wf_labels = [label for label, _rd, _spec in stage_specs]
    root_written = _write_run_spec(
        ex,
        root,
        workflow.as_dict(),
        source="run_gwas",
        job_stage="benchmark",
        workflow_stage_labels=wf_labels,
    )
    if not root_written.ok:
        return {**res, "ok": False, "error": root_written.stderr or root_written.stdout}
    submitted = submit_job(run_dir=root, ensure_image=ensure_image)
    if not submitted.get("ok"):
        return {**res, "ok": False, "submission": submitted,
                "error": submitted.get("error", "gwas submission failed")}
    res["job_id"] = submitted["job_id"]
    res["scheduler"] = submitted.get("scheduler")
    res["submission"] = submitted
    return res


@mcp.tool()
def find_unannotated_consensus(runs: list[dict[str, Any]], sample: str, assay: str,
                               common_peaks: str, out_name: str,
                               genome: str | None = None, fimo_root: str | None = None,
                               motif_db: str | None = None,
                               include_experimental: bool = False,
                               overlap_fraction: float = 0.5,
                               center_distance: float = 15,
                               max_width: int = 80, width_ratio: float = 3,
                               min_support: int = 3, support_fraction: float = 0.6,
                               submit: bool = False,
                               ensure_image: bool = True) -> dict[str, Any]:
    """Find footprint cores supported by motif-agnostic callers but unannotated by JASPAR.

    Each item in ``runs`` requires ``caller`` plus either ``footprint_bed`` or
    ``run_dir``. An optional ``annotation_dir`` supplies the prior motif-stage
    annotations; when present its BED coordinates must match exactly. The stage
    re-audits the full supplied TRANSFAC/FIMO panel before accepting candidates.

    Eligible primary callers are RGT-HINT, Wellington, DNase2TF, Neph and
    Footprint-tools. Set include_experimental for scPrinter or TRAIL.
    PRINT is an alias of scPrinter and does not receive a second vote.
    One caller receives one vote. A majority candidate requires at least three
    distinct callers. The output is a candidate footprint set; motif discovery
    and TF assignment remain separate validation steps.
    """
    if not isinstance(runs, list) or len(runs) < 2:
        return {"ok": False, "error": "runs must contain at least two caller records"}
    refused = _formal_consensus_inputs(runs)
    if refused:
        return refused
    normalized_assay = normalize_assay(assay)
    if normalized_assay not in {"ATAC-seq", "DNase-seq", "scATAC"}:
        return {"ok": False, "error": "assay must be ATAC-seq, DNase-seq or scATAC"}
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    selected_genome = explicit_genome_build(genome)
    if not selected_genome:
        return genome_clarification_needed()
    selected_fimo = fimo_root or CFG.fimo_root
    selected_motif_db = motif_db or CFG.motif_db_transfac or CFG.motif_db
    required_paths = [common_peaks, selected_fimo, selected_motif_db]
    allowed = {"hint": "HINT", "rgt-hint": "HINT", "rgthint": "HINT",
               "wellington": "Wellington", "dnase2tf": "DNase2TF",
               "neph": "Neph", "footprint-tools": "Footprint-tools"}
    if include_experimental:
        allowed.update({
            "scprinter": "scPrinter",
            "scprinter-print": "scPrinter",
            "print": "scPrinter",
            "trail": "TRAIL",
        })
    manifest_runs, seen = [], set()
    try:
        for item in runs:
            if not isinstance(item, dict) or not item.get("caller"):
                raise ValueError("every run requires caller")
            key = str(item["caller"]).strip().lower().replace("_", "-")
            if key not in allowed:
                raise ValueError(f"{item['caller']!r} is not an eligible motif-independent caller")
            caller = allowed[key]
            if caller in seen:
                raise ValueError(f"duplicate caller {caller}; each method receives one vote")
            seen.add(caller)
            if not item.get("footprint_bed") and not item.get("run_dir"):
                raise ValueError(f"{caller}: footprint_bed or run_dir is required")
            row = {"caller": caller, "sample": sample, "assay": normalized_assay,
                   "genome": selected_genome}
            for field in ("footprint_bed", "run_dir", "annotation_dir"):
                if item.get(field):
                    row[field] = str(item[field])
                    required_paths.append(str(item[field]))
            manifest_runs.append(row)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    unsafe = [path for path in required_paths if not path or not is_safe_path(str(path))]
    if unsafe:
        return {"ok": False, "error": f"unsafe or missing path: {unsafe[0]}"}
    parameters = {"overlap_fraction": overlap_fraction, "center_distance": center_distance,
                  "max_width": max_width, "width_ratio": width_ratio,
                  "min_support": min_support, "support_fraction": support_fraction}
    numeric = (overlap_fraction, center_distance, max_width, width_ratio,
               min_support, support_fraction)
    if (not all(math.isfinite(value) for value in numeric) or
            not 0 < overlap_fraction <= 1 or not 0 < support_fraction <= 1 or
            center_distance < 0 or max_width < 1 or width_ratio < 1 or min_support < 3):
        return {"ok": False, "error": "invalid consensus thresholds; fractions must be in "
                "(0,1], widths/distances must be nonnegative, and min_support must be >=3"}
    manifest = {"sample": sample, "assay": normalized_assay, "genome": selected_genome,
                "common_peaks": common_peaks, "fimo_root": selected_fimo,
                "motif_db": selected_motif_db, "include_experimental": include_experimental,
                "parameters": parameters, "runs": manifest_runs}
    run_dir = _run_dir(out_name)
    manifest_path = f"{run_dir}/consensus_inputs.json"
    spec = build_downstream_spec(CFG, "unannotated_consensus", outdir=run_dir,
                                 extra={"consensus_manifest": manifest_path})
    spec.files[manifest_path] = json.dumps(manifest, indent=2) + "\n"
    if not submit:
        return {"ok": True, "preview": True, "run_dir": run_dir,
                "manifest": manifest, "inner_cmd": spec.inner_cmd,
                "spec": spec.as_dict(), "warnings": spec.warnings}
    ex = _executor()
    made = ex.mkdirs(run_dir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout, "run_dir": run_dir}
    for path, content in spec.files.items():
        written = ex.write_file(path, content)
        if not written.ok:
            return {"ok": False, "error": written.stderr or written.stdout, "run_dir": run_dir}
    written = _write_run_spec(
        ex,
        run_dir,
        spec.as_dict(),
        source="unannotated_consensus",
        job_stage="unannotated_consensus",
    )
    if not written.ok:
        return {"ok": False, "error": written.stderr or written.stdout, "run_dir": run_dir}
    submitted = submit_job(run_dir=run_dir, ensure_image=ensure_image)
    return ({**submitted, "stage": "unannotated_consensus", "manifest": manifest}
            if submitted.get("ok") else submitted)


@mcp.tool()
def build_footprint_consensus(
    runs: list[dict[str, Any]],
    sample: str,
    assay: str,
    out_name: str,
    genome: str | None = None,
    common_peaks: str | None = None,
    min_methods: int | None = None,
    mode: str = "cluster",
    submit: bool = False,
    ensure_image: bool = True,
) -> dict[str, Any]:
    """Build a multi-caller convinced-footprint BED from completed registry runs.

    Each item in ``runs`` needs ``caller`` (registry name) plus ``footprint_bed`` or
    ``run_dir`` pointing at ``footprints.bed``. Use the same sample, assay, and genome
    for every caller. The primary output is ``consensus_footprints.bed`` (BED5, column 5
    = distinct-caller support). Feed that file into ``run_downstream(stage='motif')`` and
    then evaluate / LDSC / gchromvar like any other footprint BED.

    ``mode``:
      - ``cluster`` (default): cross-method overlap hulls (benchmark convince-footprint).
      - ``coverage``: sub-intervals where >= ``min_methods`` callers overlap.
      - ``cluster_transitive``: legacy transitive union sweep.

    ``min_methods`` defaults to max(2, ceil(0.6 * n_callers)). Optional ``common_peaks``
    restricts inputs to intervals inside that BED universe (same semantics as
    ``find_unannotated_consensus``).
    """
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    selected_genome = explicit_genome_build(genome)
    if not selected_genome:
        return genome_clarification_needed()
    refused = _formal_consensus_inputs(runs)
    if refused:
        return refused
    registry_path = Path(CFG.registry_path)
    try:
        manifest_runs, required_paths = normalize_consensus_runs(
            runs,
            registry_path=registry_path,
            sample=sample,
            assay=assay,
            genome=selected_genome,
        )
    except (TypeError, ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc)}
    param_err = validate_consensus_parameters(mode, min_methods, len(manifest_runs))
    if param_err:
        return {"ok": False, "error": param_err}
    if common_peaks:
        required_paths.append(common_peaks)
    path_err = validate_consensus_paths(required_paths)
    if path_err:
        return {"ok": False, "error": path_err}
    manifest = build_consensus_manifest(
        sample=sample,
        assay=assay,
        genome=selected_genome,
        runs=manifest_runs,
        common_peaks=common_peaks,
        min_methods=min_methods,
        mode=mode,
    )
    run_dir = _run_dir(out_name)
    manifest_path = f"{run_dir}/consensus_inputs.json"
    spec = build_downstream_spec(
        CFG,
        "footprint_consensus",
        outdir=run_dir,
        extra={"consensus_manifest": manifest_path},
    )
    spec.files[manifest_path] = json.dumps(manifest, indent=2) + "\n"
    if not submit:
        return {
            "ok": True,
            "preview": True,
            "run_dir": run_dir,
            "manifest": manifest,
            "consensus_footprint_bed": f"{run_dir}/consensus_footprints.bed",
            "inner_cmd": spec.inner_cmd,
            "spec": spec.as_dict(),
            "warnings": spec.warnings,
        }
    ex = _executor()
    made = ex.mkdirs(run_dir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout, "run_dir": run_dir}
    for path, content in spec.files.items():
        written = ex.write_file(path, content)
        if not written.ok:
            return {"ok": False, "error": written.stderr or written.stdout, "run_dir": run_dir}
    written = _write_run_spec(
        ex,
        run_dir,
        spec.as_dict(),
        source="footprint_consensus",
        job_stage="footprint_consensus",
    )
    if not written.ok:
        return {"ok": False, "error": written.stderr or written.stdout, "run_dir": run_dir}
    submitted = submit_job(run_dir=run_dir, ensure_image=ensure_image)
    if not submitted.get("ok"):
        return submitted
    return {
        **submitted,
        "stage": "footprint_consensus",
        "manifest": manifest,
        "consensus_footprint_bed": f"{run_dir}/consensus_footprints.bed",
    }


@mcp.tool()
def plan_footprint_consensus_evaluate(
    runs: list[dict[str, Any]],
    sample: str,
    assay: str,
    consensus_out_name: str,
    evaluate_out_name: str,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    peaks: str | None = None,
    metrics_axis: str = "footprint_auprc",
    motif_stage: str | None = None,
    min_methods: int | None = None,
    mode: str = "cluster",
    common_peaks: str | None = None,
    genome: str | None = None,
) -> dict[str, Any]:
    """Plan consensus → motif → evaluate (and optional mpbs_peak) after multi-caller runs.

    Does not submit jobs. Call ``build_footprint_consensus`` first (or include its
    parameters here for manifest preview), then ``run_downstream`` for each returned step.
    """
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    selected_genome = explicit_genome_build(genome)
    if not selected_genome:
        return genome_clarification_needed()
    registry_path = Path(CFG.registry_path)
    try:
        manifest_runs, required_paths = normalize_consensus_runs(
            runs,
            registry_path=registry_path,
            sample=sample,
            assay=assay,
            genome=selected_genome,
        )
    except (TypeError, ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc)}
    param_err = validate_consensus_parameters(mode, min_methods, len(manifest_runs))
    if param_err:
        return {"ok": False, "error": param_err}
    if common_peaks:
        required_paths.append(common_peaks)
    path_err = validate_consensus_paths(required_paths)
    if path_err:
        return {"ok": False, "error": path_err}
    manifest = build_consensus_manifest(
        sample=sample,
        assay=assay,
        genome=selected_genome,
        runs=manifest_runs,
        common_peaks=common_peaks,
        min_methods=min_methods,
        mode=mode,
    )
    bound_plan = _active_frozen_plan()
    explicit_bed = next(
        (str(item.get("footprint_bed")) for item in runs if isinstance(item, dict) and item.get("footprint_bed")),
        None,
    )
    workflow = plan_consensus_evaluate_workflow(
        consensus_out_name=consensus_out_name,
        evaluate_out_name=evaluate_out_name,
        runs_root=CFG.runs_root,
        chip_bed=chip_bed,
        tf_list=tf_list,
        peaks=peaks,
        metrics_axis=metrics_axis,
        motif_stage=(motif_stage or "motif").strip(),
        consensus_bed=None if isinstance(bound_plan, dict) else explicit_bed,
        plan=bound_plan if isinstance(bound_plan, dict) and isinstance(bound_plan.get("workflow"), dict) else None,
    )
    return {
        **workflow,
        "consensus_manifest_preview": manifest,
        "build_tool": "build_footprint_consensus",
    }


def _submit_prep_spec(spec: JobSpec, run_dir: str, *, stage: str,
                      submit: bool, ensure_image: bool,
                      artifacts: dict[str, str] | None = None,
                      chromosome_compatibility: dict[str, Any] | None = None,
                      chromosome_inputs: dict[str, Any] | None = None,
                      chromosome_format: dict[str, Any] | None = None) -> dict[str, Any]:
    """Preview or submit a prep JobSpec; shared by all run_* prep tools."""
    from .job_submit import submit_prep_spec

    return submit_prep_spec(
        CFG,
        _executor(),
        spec,
        run_dir,
        stage=stage,
        submit=submit,
        ensure_image=ensure_image,
        request_plan=current_request_plan() or {},
        artifacts=artifacts,
        chromosome_compatibility=chromosome_compatibility,
        chromosome_inputs=chromosome_inputs,
        chromosome_format=chromosome_format,
    )


def _resolved_peak_genome(genome: str | None, genome_size: str | None) -> tuple[str, str]:
    """Assembly id and MACS2 ``-g`` for the active request."""
    from .peak_calling_plan import resolve_peak_genome

    from .genome_refs import explicit_genome_build

    planned = explicit_genome_build((current_request_plan() or {}).get("genome"))
    return resolve_peak_genome(genome, genome_size, fallback=planned)


@mcp.tool()
def plan_peak_calling(bam: str, out_name: str, assay: str | None = None,
                      genome: str | None = None,
                      genome_size: str | None = None, qvalue: str | None = None,
                      macs_args: str | None = None, chroms: str | None = None,
                      max_regions: int | None = None,
                      confirm_peak_calling: bool = False) -> dict[str, Any]:
    """Preview MACS2 peak calling before ``run_peak_calling`` submits the job.

    Upstream of ``prepare_run(peaks=...)``. Pair with ``plan_peaks_source`` when
    the user has no peaks file yet (deaminase / ACCESS-ATAC benchmark default:
    ``assay='deaminase'``, MACS2 on the deaminase BAM).

    Show ``peak_calling_plan``, get user OK, then ``run_peak_calling(...,
    confirm_peak_calling=True)``.
    """
    from .genome_refs import genome_clarification_needed

    build, gsize = _resolved_peak_genome(genome, genome_size)
    if not build:
        return genome_clarification_needed()
    plan = _plan_peak_calling(
        bam=bam,
        out_name=out_name,
        assay=assay,
        runs_root=str(CFG.runs_root),
        confirm_peak_calling=confirm_peak_calling,
        genome=build,
        genome_size=gsize,
        qvalue=qvalue,
        macs_args=macs_args,
        chroms=chroms,
        max_regions=max_regions,
    )
    return {
        "ok": plan.get("confirmed") is True,
        "peak_calling_plan": plan,
        "next": plan.get("next"),
    }


@mcp.tool()
@managed_science_tool("prep_chain")
def run_peak_calling(bam: str, out_name: str, assay: str | None = None,
                     blacklist: str | None = None,
                     genome: str | None = None, genome_size: str | None = None,
                     qvalue: str | None = None, macs_args: str | None = None,
                     chroms: str | None = None, min_width: int | None = None,
                     max_width: int | None = None, resize: int | None = None,
                     top_n: int | None = None, max_regions: int | None = None,
                     confirm_peak_calling: bool = False,
                     confirm_peaks_source: bool = False,
                     submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Call peaks from a BAM with MACS2, then filter/subset them.

    This is UPSTREAM of the callers: the peaks.narrowPeak it writes is what you
    then pass to prepare_run(peaks=...). Runs in biotools, which has MACS2 2.2.9.1
    (the scprinter image ships macs3 only).

    Validated MACS2 recipe: --nomodel --shift -100 --extsize 200
    -q 0.05. The Tn5 --shift/--extsize window is dropped for DNase, where the read
    5' end already is the cut site, and -f BAMPE is used only when the BAM really
    has paired reads.

    The filter arguments double as the smoke-test switch. scPrinter's own tutorial
    runs on ~10 regions of chr20 and finishes in minutes, where a genome-wide peak
    set trains for hours:

        run_peak_calling(bam=..., out_name="toy", chroms="chr20",
                         top_n=10, resize=1000)

    Args:
        bam: aligned reads to call peaks from.
        out_name: run directory name under runs_root.
        assay: ATAC-seq | scATAC | DNase-seq | deaminase — picks the MACS2 window.
        blacklist: BED of regions to drop peaks overlapping; defaults to
            references.blacklist from the config.
        genome: hg38 | hg19 | mm39 | mm10. Selects MACS2 -g (hs or mm),
            plus FASTA and blacklist, when genome_size is omitted. Defaults to
            the confirmed request plan, then config genome.
        genome_size: MACS2 -g override (hs, mm, or a numeric effective size).
            Omit to derive it from genome.
        qvalue: MACS2 -q (default 0.05).
        macs_args: full override of the MACS2 model flags, e.g. "--nomodel --extsize 150".
        chroms: comma list of chromosomes to keep, or "all". Defaults to the
            primary assembly (chr1-22,X,Y), which drops chrM and alt/random contigs.
        min_width: drop peaks narrower than this.
        max_width: drop peaks wider than this.
        resize: rewrite every peak to this fixed width around its summit.
        top_n: keep only the N highest-scoring peaks (by signalValue).
        max_regions: hard cap after all other filters — the toy-mode switch.
        confirm_peak_calling: user confirmed after ``plan_peak_calling``.
        confirm_peaks_source: also accepted after ``plan_peaks_source`` (macs2 path).
        submit: submit now (True) or just preview the spec (False).
        ensure_image: pull the container image on the submit host first.
    """
    from .execution_entry import guard_public_execution
    from .genome_refs import genome_clarification_needed
    from .peak_calling_plan import require_peak_assay

    refused = guard_public_execution("run_peak_calling", "prep_chain")
    if refused:
        return refused
    filled = _with_declared_demo(bam=bam, assay=assay, genome=genome, chroms=chroms)
    bam = filled["bam"]
    assay = filled["assay"]
    genome = filled["genome"]
    chroms = filled["chroms"]

    _canon_assay, refused_assay = require_peak_assay(assay)
    if refused_assay is not None:
        return refused_assay
    assay = _canon_assay
    build, gsize = _resolved_peak_genome(genome, genome_size)
    if not build:
        return genome_clarification_needed()
    if asks("peaks") and not confirmation_satisfied(
        "peaks", confirm_peak_calling or confirm_peaks_source,
    ):
        plan = _plan_peak_calling(
            bam=bam,
            out_name=out_name,
            assay=assay,
            runs_root=str(CFG.runs_root),
            genome=build,
            genome_size=gsize,
            qvalue=qvalue,
            macs_args=macs_args,
            chroms=chroms,
            max_regions=max_regions,
            confirm_peak_calling=False,
        )
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "peak calling not confirmed",
            "peak_calling_plan": plan,
            "next": plan.get("next"),
        }
    run_dir = _run_dir(out_name)
    extra: dict[str, str] = {"genome": build, "genome_size": gsize}
    for key, val in (("qvalue", qvalue),
                     ("macs_args", macs_args), ("chroms", chroms),
                     ("min_width", min_width), ("max_width", max_width),
                     ("resize", resize), ("top_n", top_n), ("max_regions", max_regions)):
        if val is not None and str(val) != "":
            extra[key] = str(val)
    spec = build_prep_spec(CFG, "peaks", outdir=run_dir, bam=bam, sample=out_name,
                           assay=assay, blacklist=blacklist, extra=extra)
    if max_regions:
        spec.warnings.insert(0, f"TOY MODE: capped at {max_regions} regions. Fine for a "
                             "smoke test; do not report results from this run.")
    from .chromosome_gate import check_local_inputs, execution_block, pending_report
    from .genome_refs import resolve_genome_build

    _peak_build, peak_fasta, peak_sizes = resolve_genome_build(CFG, build)
    peaks_out = f"{run_dir}/peaks.narrowPeak"
    chrom_inputs = {
        "genome": build,
        "genome_confirmation": "confirmed",
        "bam": bam,
        "peaks": peaks_out,
        "peaks_origin": "macs2",
        "fasta": peak_fasta,
        "chrom_sizes": peak_sizes,
        "caller": "macs2",
        "scheduled_outputs": [{"path": peaks_out, "producer": "macs2"}],
        "require_reference": True,
    }
    local_inputs = {key: value for key, value in chrom_inputs.items() if key != "scheduled_outputs"}
    chrom_report = check_local_inputs(**local_inputs)
    blocked_chrom = execution_block(chrom_report)
    if blocked_chrom:
        blocked_chrom["generated_peaks_validation"] = chrom_report
        blocked_chrom["peaks_origin"] = "macs2"
        return blocked_chrom
    submitted = _submit_prep_spec(
        spec, run_dir, stage="peaks", submit=submit,
        ensure_image=ensure_image,
        artifacts={"peaks": peaks_out},
        chromosome_compatibility=chrom_report,
        chromosome_inputs=chrom_inputs,
    )
    if isinstance(submitted, dict):
        submitted["chromosome_compatibility"] = chrom_report
        submitted["generated_peaks_validation"] = (
            chrom_report if Path(peaks_out).is_file() else pending_report(path=peaks_out)
        )
    return submitted


@mcp.tool()
@managed_science_tool("prep_chain")
def run_pseudocutsite(bam: str, out_name: str, peaks: str | None = None,
                      min_coverage: int | None = None,
                      max_regions: int | None = None,
                      chrom_sizes: str | None = None,
                      peaks_source: str | None = None,
                      confirm_peaks_source: bool = False,
                      macs_peaks_out_name: str | None = None,
                      bam_layout: str = "",
                      confirm_bam_layout: bool = False,
                      submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Convert a deaminase BAM into a pseudo-cutsite BAM for cut-site callers.

    UPSTREAM of prepare_run: pass the resulting pseudo_cutsite BAM with
    assay='pseudo-cutsite'. ACCESS-ATAC does not need this stage.

    Args:
        bam: deaminase BAM with MD tags (required for C->T / G->A edit calls).
        peaks: accessible regions to scan.
        out_name: run directory name under runs_root.
        min_coverage: coverage floor to keep an edit site (default 10).
        max_regions: optional cap on peaks scanned (smoke / toy).
        chrom_sizes: genome sizes for bedtobam; derived from BAM header if omitted.
        peaks_source: supply | macs2 when peaks= is omitted (ask user first).
        confirm_peaks_source: required after user chooses supply vs MACS2.
        macs_peaks_out_name: out_name for run_peak_calling when using MACS2.
        bam_layout: ``paired`` (default, bedpetobam) or ``single`` (bedtobam).
        confirm_bam_layout: required True after user confirms layout choice.
        submit: submit now or preview.
        ensure_image: pull the container image first.
    """
    peaks_gate = _peaks_source_gate(
        stage="pseudocutsite",
        caller="pseudocutsite",
        peaks=peaks,
        peaks_source=peaks_source,
        confirm_peaks_source=confirm_peaks_source,
        skip_peaks_check=False,
        caller_info={"inputs": {"required": ["bam", "peaks"]}},
        bam=bam,
        assay="deaminase",
        out_name=out_name,
        macs_peaks_out_name=macs_peaks_out_name,
    )
    if peaks_gate:
        return peaks_gate
    if not peaks_path_provided(peaks):
        return {"ok": False, "error": "peaks path required for pseudocutsite"}
    gate = _bam_layout_confirmation(
        stage="pseudocutsite",
        bam_layout=bam_layout or None,
        confirm_bam_layout=confirm_bam_layout,
        source_hint=(
            "Synthetic BAM from the edit-site BED. Upstream builds it only with "
            "bedtools bedtobam (single-end) — there is no paired branch for this "
            "stage, so 'single' is the validated layout."
        ),
    )
    if gate:
        return gate
    layout = normalize_bam_layout(bam_layout) or default_bam_layout("pseudocutsite")
    run_dir = _run_dir(out_name)
    extra: dict[str, str] = {"paired_end": _paired_end_flag(layout, "pseudocutsite")}
    for key, val in (("min_coverage", min_coverage), ("max_regions", max_regions),
                     ("chrom_sizes", chrom_sizes)):
        if val is not None and str(val) != "":
            extra[key] = str(val)
    bam_name = "pseudo_cutsite.paired.bam" if layout == "paired" else "pseudo_cutsite.bam"
    spec = build_prep_spec(CFG, "pseudocutsite", outdir=run_dir, bam=bam, peaks=peaks,
                           sample=out_name, assay="deaminase", extra=extra)
    return _submit_prep_spec(
        spec, run_dir, stage="pseudocutsite", submit=submit, ensure_image=ensure_image,
        artifacts={"bam": f"{run_dir}/{bam_name}",
                   "bed": f"{run_dir}/pseudo_cutsite.bed"})


@mcp.tool()
@managed_science_tool("prep_chain")
def run_deaminase_prep(fastq_r1: str, fastq_r2: str, out_name: str,
                       bwa_index: str | None = None, mapq_min: int | None = None,
                       publish_bam: str | None = None,
                       confirm_bam_layout: bool = False,
                       submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Trim + align deaminase FASTQs to a filtered BAM (fastp + bwa + markdup).

    UPSTREAM of run_pseudocutsite / ACCESS-ATAC. Default BWA index is
    references.genome_fasta from the config.

    Args:
        fastq_r1 / fastq_r2: paired-end reads.
        out_name: run directory name under runs_root.
        bwa_index: BWA index prefix (defaults to genome_fasta).
        mapq_min: MAPQ filter (default 30).
        publish_bam: optional durable path to hardlink/copy the filtered BAM.
        confirm_bam_layout: confirm paired-end alignment output (always PE from
            FASTQ pair); downstream ``run_pseudocutsite`` defaults to paired synth BAM.
        submit: submit now or preview.
        ensure_image: pull the container image first.
    """
    gate = _bam_layout_confirmation(
        stage="deaminase_prep",
        bam_layout="paired",
        confirm_bam_layout=confirm_bam_layout,
        source_hint="Aligns paired FASTQs → paired-end filtered.bam.",
    )
    if gate:
        return gate
    run_dir = _run_dir(out_name)
    extra: dict[str, str] = {}
    for key, val in (("bwa_index", bwa_index), ("mapq_min", mapq_min),
                     ("publish_bam", publish_bam)):
        if val is not None and str(val) != "":
            extra[key] = str(val)
    spec = build_prep_spec(CFG, "deaminase_prep", outdir=run_dir, sample=out_name,
                           fastq_r1=fastq_r1, fastq_r2=fastq_r2, extra=extra)
    return _submit_prep_spec(
        spec, run_dir, stage="deaminase_prep", submit=submit, ensure_image=ensure_image,
        artifacts={"bam": f"{run_dir}/filtered.bam"})


@mcp.tool()
@managed_science_tool("prep_chain")
def run_scatac_pseudobulk(fragments: str, out_name: str,
                          mode: str = "",
                          barcodes: str | None = None,
                          barcode_map: str | None = None,
                          chrom_sizes: str | None = None,
                          min_cells: int | None = None,
                          max_fragment_lines: int | None = None,
                          call_peaks: bool = False,
                          assay: str = "scATAC",
                          confirm_merge_all: bool = False,
                          confirm_cell_types: bool = False,
                          cell_types: str | None = None,
                          peaks_source: str | None = None,
                          confirm_peaks_source: bool = False,
                          bam_layout: str = "",
                          confirm_bam_layout: bool = False,
                          submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Aggregate scATAC fragments.tsv.gz into a pseudo-bulk BAM.

    Modes: library (whitelist via barcodes), by-celltype (barcode_map =
    barcode\\tcell_type TSV), merge-all (every fragment barcode). Do not
    default to merge-all: if barcodes/h5ad/map are missing, ask the user.
    Optional call_peaks runs the peaks driver on each BAM.

    Args:
        fragments: 10x-style fragments.tsv.gz.
        out_name: run directory name under runs_root.
        mode: library | by-celltype | merge-all. Empty → return a confirmation
            prompt instead of submitting.
        barcodes: barcode whitelist (library mode).
        barcode_map: barcode→cell_type TSV (by-celltype mode).
        chrom_sizes: genome sizes for bedtobam (defaults to config chrom_sizes).
        min_cells: minimum barcodes per cell type (by-celltype; default 50).
        max_fragment_lines: early stop for smoke tests.
        call_peaks: also run MACS2 via the peaks driver (same as peaks_source=macs2).
        assay: passed to peak calling when call_peaks is set.
        peaks_source: when call_peaks is False, ask supply vs macs2 for downstream
            callers; macs2 sets call_peaks=True on submit.
        confirm_peaks_source: confirm peaks strategy before pseudo-bulk submit.
        confirm_merge_all: required True when mode=merge-all (no whitelist).
        confirm_cell_types: required True for by-celltype unless cell_types is set.
            It does not replace a declared list. A missing list is not all types.
        cell_types: 'all' or a comma-separated list. The value is forwarded to
            the driver. One named type writes and returns only that type's BAM.
        bam_layout: ``paired`` (default, bedpetobam → pseudo_bulk.paired.bam) or
            ``single`` (bedtobam → pseudo_bulk.bam).
        confirm_bam_layout: required True after user confirms layout choice.
        submit: submit now or preview.
        ensure_image: pull the container image first.
    """
    mode_n = (mode or "").strip().lower().replace("_", "-")
    has_bc = bool(barcodes and str(barcodes).strip())
    has_map = bool(barcode_map and str(barcode_map).strip())
    ask = {
        "ok": False,
        "needs_confirmation": True,
        "stage": "scatac_pseudobulk",
        "modes": {
            "library": "barcode whitelist → one whole-library BAM (pass barcodes=)",
            "by-celltype": "per cell type (pass barcode_map= and cell_types= or confirm_cell_types=True)",
            "merge-all": "merge EVERY fragment barcode — only with confirm_merge_all=True",
        },
        "ask": (
            "No barcode file / cell-type map was implied. Choose mode=library "
            "(barcodes=), mode=by-celltype (barcode_map= + which cell types), "
            "or mode=merge-all with confirm_merge_all=True."
        ),
    }
    if not mode_n:
        if has_bc:
            ask["suggested_mode"] = "library"
            ask["ask"] = "Barcodes path given. Re-call with mode='library' after confirming one whole-library bulk."
        elif has_map:
            ask["suggested_mode"] = "by-celltype"
            ask["ask"] = (
                "barcode_map given. Confirm which cell types (cell_types='all' or a "
                "comma list, or confirm_cell_types=True), then mode='by-celltype'."
            )
        return ask
    if mode_n not in ("library", "by-celltype", "merge-all"):
        ask["error"] = f"unknown mode {mode!r}"
        return ask
    if mode_n == "library" and not has_bc:
        ask["mode"] = "library"
        ask["ask"] = "mode=library requires barcodes= (whitelist). Do not fall through to merge-all."
        return ask
    if mode_n == "by-celltype":
        if not has_map:
            ask["mode"] = "by-celltype"
            ask["ask"] = "mode=by-celltype requires barcode_map= (barcode\\tcell_type TSV)."
            return ask
        cts = (cell_types or "").strip()
        if not confirmation_satisfied("cell_types", confirm_cell_types) and not cts:
            ask["mode"] = "by-celltype"
            ask["ask"] = (
                "Which cell types? Re-call with cell_types='all' or a comma-separated "
                "list, or confirm_cell_types=True for all types passing min_cells."
            )
            return ask
    if mode_n == "merge-all" and not confirmation_satisfied("merge_all", confirm_merge_all):
        ask["mode"] = "merge-all"
        ask["ask"] = (
            "No barcode whitelist: merging all fragment barcodes can include low-quality "
            "cells. Re-call with confirm_merge_all=True, or pass barcodes=/barcode_map=."
        )
        return ask
    if not call_peaks and not confirmation_satisfied("peaks", confirm_peaks_source):
        return {
            "ok": False,
            "needs_confirmation": True,
            "stage": "scatac_pseudobulk",
            "peaks_plan": _plan_peaks_source(
                stage="scatac_pseudobulk",
                caller=None,
                peaks=None,
                peaks_source=peaks_source,
                confirm_peaks_source=False,
                bam="(after pseudo-bulk BAM is built)",
                assay=assay,
                out_name=out_name,
            ),
            "ask": (
                "No peaks for downstream footprint callers. Supply peaks later "
                "(peaks_source=supply) or MACS2-call on the pseudo-bulk BAM "
                "(peaks_source=macs2 → sets call_peaks=True)."
            ),
            "next": (
                "Re-call with confirm_peaks_source=True and peaks_source='supply'|'macs2'."
            ),
        }
    if call_peaks or normalize_peaks_source(peaks_source) == "macs2":
        call_peaks = True
    gate = _bam_layout_confirmation(
        stage="scatac_pseudobulk",
        bam_layout=bam_layout or None,
        confirm_bam_layout=confirm_bam_layout,
        source_hint="Fragment aggregation → pseudo-BAM; paired-end matches published K562 scATAC.",
    )
    if gate:
        return gate
    layout = normalize_bam_layout(bam_layout) or default_bam_layout("scatac_pseudobulk")
    run_dir = _run_dir(out_name)
    extra: dict[str, str] = {
        "mode": mode_n,
        "call_peaks": "1" if call_peaks else "0",
        "paired_end": _paired_end_flag(layout, "scatac_pseudobulk"),
    }
    for key, val in (("barcodes", barcodes), ("barcode_map", barcode_map),
                     ("chrom_sizes", chrom_sizes), ("min_cells", min_cells),
                     ("max_fragment_lines", max_fragment_lines)):
        if val is not None and str(val) != "":
            extra[key] = str(val)
    selected = (cell_types or "").strip()
    if selected:
        extra["cell_types"] = selected
    if not extra.get("chrom_sizes") and CFG.chrom_sizes:
        extra["chrom_sizes"] = CFG.chrom_sizes
    if call_peaks and "genome" not in extra:
        from .request_plan import current_request_plan

        planned = current_request_plan() or {}
        genome = str(planned.get("genome") or "").strip()
        if genome:
            extra["genome"] = genome
    from .execution_units import single_cell_type_dir

    bam_name = "pseudo_bulk.paired.bam" if layout == "paired" else "pseudo_bulk.bam"
    cell_dir = single_cell_type_dir(run_dir, selected)
    bam_artifact = f"{cell_dir}/{bam_name}" if cell_dir else f"{run_dir}/{bam_name}"
    bed_artifact = f"{cell_dir}/pseudo_bulk.bed" if cell_dir else f"{run_dir}/pseudo_bulk.bed"
    adapted = _harmonize_interval_inputs(
        run_dir, {"fragments": fragments}, caller="scatac_pseudobulk",
    )
    if adapted.get("status") == "BLOCKED":
        adapted["run_dir"] = run_dir
        adapted["submitted"] = False
        adapted["executed"] = False
        return adapted
    fragments = adapted.get("outputs", {}).get("fragments", fragments)
    spec = build_prep_spec(CFG, "scatac_pseudobulk", outdir=run_dir, sample=out_name,
                           fragments=fragments, assay=assay, extra=extra)
    return _submit_prep_spec(
        spec, run_dir, stage="scatac_pseudobulk", submit=submit,
        ensure_image=ensure_image,
        artifacts={"bam": bam_artifact, "bed": bed_artifact},
        chromosome_inputs={"fragments": fragments, "genome": None, "require_reference": False},
        chromosome_format=adapted)


@mcp.tool()
@managed_science_tool("prep_chain")
def run_bedpe_pseudobulk(bedpe: str, out_name: str,
                         ann_table: str | None = None,
                         sample: str = "",
                         mode: str = "",
                         chrom_sizes: str | None = None,
                         min_cells: int | None = None,
                         call_peaks: bool = True,
                         assay: str = "",
                         submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Aggregate a snATAC BEDPE fragment file into pseudo-bulk BAM(s).

    Route B: the ORIGINAL BEDPE is kept, so ``bedtools bedpetobam`` preserves
    both mate blocks — unlike ``run_scatac_pseudobulk``, which collapses a
    fragments.tsv.gz row to 1bp endpoints. Registry stage ``bedpe_pseudobulk``.

    Modes:
      * by-celltype (default when ann_table is given): split this sample's BEDPE
        by the annotation table's celltype column, then one pseudo-bulk per cell
        type under <run_dir>/<slug>/ (BAM + MACS2 peaks + bulk TOML).
      * library (default without ann_table): one whole-sample pseudo-bulk.

    Args:
        bedpe: per-sample BEDPE fragment file (.bedpe[.gz]).
        out_name: run directory name under runs_root.
        ann_table: nucleus annotation ``sample\\tbarcode\\tcelltype`` TSV. The
            table may hold many samples; only rows for ``sample`` are used.
            Required for by-celltype.
        sample: sample id matching the BEDPE filename suffix and the annotation
            'sample' column (defaults to out_name).
        mode: by-celltype | library. Empty → by-celltype if ann_table else library.
        chrom_sizes: genome sizes for bedpetobam (defaults to config chrom_sizes).
        min_cells: skip cell types with fewer nuclei (by-celltype; default 50).
        call_peaks: run MACS2 on each pseudo-bulk BAM (default True).
        assay: peak-calling assay. ATAC selects the BAMPE Tn5 window.
            Omitted or unrecognized assays stay unresolved and are not run.
        submit: submit now or preview.
        ensure_image: pull the container image first.
    """
    mode_n = (mode or "").strip().lower().replace("_", "-")
    has_ann = bool(ann_table and str(ann_table).strip())
    if not mode_n:
        mode_n = "by-celltype" if has_ann else "library"
    if mode_n not in ("by-celltype", "library"):
        return {"ok": False, "needs_confirmation": True, "stage": "bedpe_pseudobulk",
                "error": f"unknown mode {mode!r}",
                "ask": "Use mode='by-celltype' (with ann_table=) or mode='library'."}
    declared_assay = resolve_bedpe_assay(assay)
    if not declared_assay["ok"]:
        return {"ok": False, "needs_confirmation": True, "stage": "bedpe_pseudobulk",
                "assay": None, "assay_status": "unresolved",
                "submitted": False, "executed": False,
                "error": declared_assay["error"],
                "ask": "Pass assay explicitly. ATAC was not assumed."}
    assay = declared_assay["assay"]
    if mode_n == "by-celltype" and not has_ann:
        return {"ok": False, "needs_confirmation": True, "stage": "bedpe_pseudobulk",
                "mode": "by-celltype",
                "ask": "mode=by-celltype requires ann_table= (sample\\tbarcode\\tcelltype "
                       "TSV). Use mode='library' for a whole-sample pseudo-bulk."}
    smp = (sample or "").strip() or out_name
    run_dir = _run_dir(out_name)
    adapted = _harmonize_interval_inputs(run_dir, {"bedpe": bedpe}, caller="bedpe_pseudobulk")
    if adapted.get("status") == "BLOCKED":
        adapted["run_dir"] = run_dir
        adapted["submitted"] = False
        adapted["executed"] = False
        return adapted
    bedpe = adapted.get("outputs", {}).get("bedpe", bedpe)
    extra: dict[str, str] = {
        "bedpe": bedpe,
        "mode": mode_n,
        "call_peaks": "1" if call_peaks else "0",
    }
    if has_ann:
        extra["ann_table"] = ann_table
    if min_cells is not None and str(min_cells) != "":
        extra["min_cells"] = str(min_cells)
    cs = (chrom_sizes or "").strip() or CFG.chrom_sizes
    if cs:
        extra["chrom_sizes"] = cs
    spec = build_prep_spec(CFG, "bedpe_pseudobulk", outdir=run_dir, sample=smp,
                           assay=assay, extra=extra)
    return _submit_prep_spec(
        spec, run_dir, stage="bedpe_pseudobulk", submit=submit,
        ensure_image=ensure_image,
        artifacts={"outdir": run_dir,
                   "bam": f"{run_dir}/pseudo_bulk.paired.bam"},
        chromosome_inputs={"bedpe": bedpe, "genome": None, "require_reference": False},
        chromosome_format=adapted)


@mcp.tool()
@managed_science_tool("prep_chain")
def run_downsample(bam: str, out_name: str, pct: int = 50, seed: int = 1,
                   submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Subsample an aligned BAM to approximately pct% of reads.

    UPSTREAM of callers / peak calling. Uses samtools view --subsample.

    Args:
        bam: source BAM.
        out_name: run directory name under runs_root.
        pct: target percent of reads to keep (100 = link/copy unchanged).
        seed: samtools --subsample-seed.
        submit: submit now or preview.
        ensure_image: pull the container image first.
    """
    run_dir = _run_dir(out_name)
    extra = {"seed": str(seed)}
    spec = build_prep_spec(CFG, "downsample", outdir=run_dir, bam=bam,
                           sample=out_name, pct=pct, extra=extra)
    return _submit_prep_spec(
        spec, run_dir, stage="downsample", submit=submit, ensure_image=ensure_image,
        artifacts={"bam": f"{run_dir}/downsampled.bam"})


@mcp.tool()
@managed_science_tool("motif")
def run_peaks_fimo(peaks: str, out_name: str,
                   tf_list: str | None = None, fimo_root: str | None = None,
                   submit: bool = False, ensure_image: bool = True) -> dict[str, Any]:
    """Peaks ∩ FIMO → evaluate-ready footprints.bed (PWM-in-OCR baseline).

    No footprint caller — FIMO motif hits overlapping accessible peaks become
    the scored BED + footprint_tf_annotations.tsv.

    Args:
        peaks: accessible regions (narrowPeak / BED).
        out_name: run directory name under runs_root.
        tf_list: one TF per line (defaults to config tf_list).
        fimo_root: FIMO tree <root>/<TF>/<MOTIF_AC>/fimo.tsv (config default).
        submit: submit now or preview.
        ensure_image: pull the container image first.
    """
    run_dir = _run_dir(out_name)
    extra: dict[str, str] = {}
    if fimo_root:
        extra["fimo_root"] = fimo_root
    if tf_list:
        extra["tf_list"] = tf_list
    elif CFG.tf_list:
        extra["tf_list"] = CFG.tf_list
    spec = build_prep_spec(CFG, "peaks_fimo", outdir=run_dir, peaks=peaks,
                           sample=out_name, extra=extra)
    return _submit_prep_spec(
        spec, run_dir, stage="peaks_fimo", submit=submit, ensure_image=ensure_image,
        artifacts={"footprints": f"{run_dir}/footprints.bed",
                   "annotations": f"{run_dir}/footprint_tf_annotations.tsv"})


@mcp.tool()
def inspect_inputs(bam: str | None = None, peaks: str | None = None,
                   ref_fasta: str | None = None, assay: str | None = None,
                   max_reads: int = 200000, timeout: int = 300,
                   counts_only: bool = False,
                   confirm_workdir: bool = False,
                   skip_workdir_check: bool = False) -> dict[str, Any]:
    """Profile input files and report what they actually are. Read-only, seconds.

    Requires a confirmed execution workdir (``plan_workdir(confirm_workdir=True)``)
    because profiling runs ``apptainer exec`` on the SSH/local execution host.

    ``plan_workdir`` only confirms the directory. It does not open the BAM or
    the peaks. Knowing a path is not a format or integrity check; this tool is
    that check. It does not list demo packages. After the workdir confirmation,
    call this BEFORE recommend_caller and prepare_run. Everything the request
    normally carries — assay, depth — is a claim by the user; this measures it
    instead, and contradicts the claim when the data disagrees.

    Reports: file format (BAM/CRAM/SAM/fragments, detected from magic bytes rather
    than the suffix), sort order, index presence, pairing, assembly, chrM survival,
    fragment-size structure, peak count/width/columns, and depth expressed as cuts
    per peak base.

    The `issues` list is the point. It catches what otherwise fails silently:
    a chr1-vs-1 mismatch between BAM and peaks returns zero footprints and no
    error; a name-sorted BAM indexes cleanly and then fetches nothing; a declared
    ATAC-seq with no tagmentation ladder means the +4/-5 cut correction every
    driver applies is being applied on a wrong label.

    Anything reported here as a `warning` is repaired automatically by the
    prepare-inputs step at run time. `error` entries are the ones that need a
    decision — `blocking: true` means at least one is present.
    An alignment that is not coordinate-sorted can be sorted with prepare_inputs
    or samtools sort after the user is told. A peak file that parses to zero
    intervals can be replaced by calling peaks again after the user is told.
    Peak or FASTA contigs that do not match the alignment are explained, and
    the user is asked.

    Args:
        bam: alignment or fragments file. BAM, CRAM, SAM (optionally gzipped),
            or a CellRanger fragments.tsv.gz.
        peaks: peak file. narrowPeak/broadPeak/gappedPeak/BED3+, tab-, comma- or
            space-separated, optionally gzip/bzip2/xz compressed.
        ref_fasta: optional FASTA used only to compare the input. It is not evidence of the input assembly, and the configured hg38 FASTA is not used when this is omitted.
        assay: the assay you believe this is — checked against the data.
        max_reads: how many records to sample for the read-level statistics.
        timeout: seconds for the remote apptainer probe (default 300). plan_cut_shift
            uses a lower ceiling so an MCP client does not kill the tool mid-flight.
        confirm_workdir: record user approval of ``runs_root`` (same as prepare_run).
        skip_workdir_check: automation only — do not use in interactive agent flows.
    """
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check, stage="inspect_inputs",
    )
    if wd:
        return wd
    filled = _with_declared_demo(
        bam=bam, peaks=peaks, ref_fasta=ref_fasta, assay=assay,
    )
    bam = filled["bam"]
    peaks = filled["peaks"]
    ref_fasta = filled["ref_fasta"]
    assay = filled["assay"]

    fasta = ref_fasta or None
    args = []
    for flag, val in (("--bam", bam), ("--peaks", peaks),
                      ("--ref-fasta", fasta), ("--assay", assay)):
        if val:
            args += [flag, shlex.quote(str(val))]
    if not bam and not peaks:
        return {
            "ok": False,
            "failed": False,
            "executed": False,
            "needs_input": ["bam", "peaks"],
            "ask": "Which input should be profiled? Give a BAM or a peaks file.",
        }
    args += ["--max-reads", str(max_reads)]
    if counts_only:
        args.append("--counts-only")

    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {
            "ok": False,
            "failed": False,
            "executed": False,
            "needs_input": ["biotools_image"],
            "ask": "Which biotools image should profile the inputs? helper_images.biotools is empty.",
        }

    mount = CFG.execution.drivers_mount.rstrip("/")
    cmd = container_exec(CFG, image,
                         f"python3 {mount}/_lib/inspect_inputs.py " + " ".join(args),
                         gpu=False)
    res = _executor().run(cmd, timeout=max(30, int(timeout)), effect=False)
    if not res.ok:
        return {"ok": False, "error": (res.stderr or res.stdout), "command": cmd}
    try:
        # The profiler prints JSON on stdout; container runtimes prepend their own
        # chatter (platform warnings, pull progress), so take from the first brace.
        start = res.stdout.index("{")
        report = json.loads(res.stdout[start:])
    except (ValueError, json.JSONDecodeError) as e:
        return {"ok": False, "error": f"could not parse the profile: {e}",
                "raw": res.stdout}
    report["ok"] = True
    if not counts_only:
        issues = list(report.get("issues") or [])
        alignment = report.get("alignment") if isinstance(report.get("alignment"), dict) else {}
        peaks_report = report.get("peaks") if isinstance(report.get("peaks"), dict) else {}
        if alignment.get("error") == "file not found" or peaks_report.get("error") == "file not found":
            report["ok"] = False
            report["needs_input"] = ["bam", "peaks"]
            report["ask"] = "An input path is missing. Ask the user to provide the file."
            return report
        if report.get("blocking"):
            from .inspect_guidance import inspect_issue_guidance

            guidance = inspect_issue_guidance(issues)
            report["ok"] = False
            report["issues"] = issues
            report["needs_confirmation"] = bool(guidance.get("needs_confirmation"))
            if guidance.get("needs_input"):
                report["needs_input"] = guidance["needs_input"]
            if guidance.get("next_steps"):
                report["next_steps"] = guidance["next_steps"]
            report["ask"] = guidance.get("ask") or (
                "Input validation found issues that need a decision. "
                "Return the issues to the user. Auto-repairable warnings stay warnings."
            )
    if assay and not counts_only:
        report["shift_plan"] = _plan_cut_shift(
            assay=assay, alignment=report.get("alignment") or {})
    return report


_LIBRARY_FILE = re.compile(
    r'(/[^\s"\']+\.(?:bam|cram|sam|fragments\.tsv\.gz|tsv\.gz|tsv))'
)


def _bam_in_text(text: str) -> str | None:
    match = _LIBRARY_FILE.search(text or "")
    return match.group(1) if match else None


def _measure_library(bam: str | None, assay: str | None) -> dict[str, Any]:
    """Read library size from the input file. Does not ask the user for a depth."""
    if not bam:
        return library_counts_from_alignment({}, assay)
    report = inspect_inputs(
        bam=bam, assay=assay, counts_only=True, max_reads=0, timeout=180)
    if not report.get("ok"):
        return {
            "ok": False, "source": "", "n_reads": None,
            "n_fragments": None, "n_barcodes": None,
            "note": "library size was not read from the input file",
        }
    return library_counts_from_alignment(report.get("alignment") or {}, assay)


def _infer_postanalysis_assay(run_dir: str, assay: str | None, ex: Any) -> str:
    """Resolve assay for post-analysis (deaminase uses C→T edit QC, not cut density)."""
    if assay and str(assay).strip():
        return normalize_assay(assay)
    base = run_dir.rstrip("/")
    for rel in ("spec.json", "footprints.summary.json"):
        res = ex.read_file(f"{base}/{rel}", max_bytes=None)
        if not (res.ok and res.stdout.strip()):
            continue
        try:
            body = json.loads(res.stdout)
        except json.JSONDecodeError:
            continue
        raw = body.get("assay") or body.get("declared_assay")
        if raw:
            return normalize_assay(str(raw))
        caller = str(body.get("caller") or "").strip().lower()
        if caller in {"access-atac", "access_atac"}:
            return "deaminase"
    return ""


@mcp.tool()
@auxiliary_tool("footprint_qc")
def analyze_footprints(run_dir: str, peaks: str | None = None, bam: str | None = None,
                       motif_db: str | None = None, ref_fasta: str | None = None,
                       assay: str | None = None,
                       flank: int = 200, max_sites: int = 5000,
                       threads: int = 4,
                       genome: str | None = None) -> dict[str, Any]:
    """Check whether a finished run actually found footprints. Runs in biotools.

    **DNase / ATAC / scATAC:** cut-site density at footprint centres vs flanks,
    against a width-matched random control in the same peaks (not an absolute
    ratio threshold).

    **Deaminase / ACCESS-ATAC:** centre vs flank **C→T edit rate** from the BAM
    (MD tags required), with the same matched control — **not** cut density, which
    is assay-mismatched for DddA libraries.

    Also reports width distribution, fraction in peaks, optional FIMO, and tabix BED.

    Args:
        run_dir: a finished run directory containing footprints.bed.
        peaks: peak file for in-peaks fraction and matched controls.
        bam: alignment (deaminase: raw BAM with MD; Tn5: prefer assay-corrected BAM).
        assay: ``deaminase`` for ACCESS-ATAC; inferred from ``spec.json`` / caller when omitted.
        motif_db: MEME motifs for optional sequence scan.
        ref_fasta: reference FASTA for FIMO. This file is the selected reference.
        genome: assembly used to choose the FASTA when ``ref_fasta`` is omitted.
            Required before motif QC. Cut-site profiling does not use a FASTA.
        flank: bp around centre for cut-site profiling (Tn5 assays only).
        max_sites: cap on footprints profiled.
        threads: parallelism for computeMatrix (Tn5 assays only).
    """
    from .genome_refs import explicit_genome_build, genome_clarification_needed, resolve_genome_build

    selected = explicit_genome_build(genome) if str(genome or "").strip() else None
    if str(genome or "").strip() and not selected:
        return genome_clarification_needed()
    fasta = (ref_fasta or "").strip()
    if not fasta and selected:
        _build, fasta, _sizes = resolve_genome_build(CFG, selected)
    if motif_db and not fasta:
        return genome_clarification_needed()
    if not is_safe_path(run_dir):
        return {"ok": False, "error": f"unsafe run_dir: {run_dir}"}
    import secrets

    from .task_plan import apply_qc_stage, qc_read_arguments, resolve_qc_input

    bound_plan = _active_frozen_plan()
    if isinstance(bound_plan, dict) and not isinstance(bound_plan.get("workflow"), dict):
        return bound_plan
    chosen = resolve_qc_input(bound_plan if isinstance(bound_plan, dict) else None, run_dir)
    if not chosen.get("ok"):
        return chosen
    authorized = str(chosen["path"])
    source_dir = str(Path(authorized).parent)
    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {"ok": False, "error": "no biotools image under helper_images in the config"}

    ex = _executor()
    staged = apply_qc_stage(ex, authorized, token=secrets.token_hex(8))
    if not staged.get("ok"):
        return {
            **staged,
            "input_source": chosen.get("source"),
            "input_path": chosen.get("path"),
            "artifact": chosen.get("artifact"),
            "verified": False,
        }
    run_dir = staged["directory"]
    authorized = staged["bed"]

    mount = CFG.execution.drivers_mount.rstrip("/")
    assay_resolved = _infer_postanalysis_assay(source_dir, assay, ex)
    args = [qc_read_arguments("analyze", authorized, run_dir),
            f"--threads {int(threads)}", f"--flank {int(flank)}", f"--max-sites {int(max_sites)}"]
    if assay_resolved:
        args.append(f"--assay {shlex.quote(assay_resolved)}")
    for flag, val in (("--peaks", peaks), ("--bam", bam), ("--motif-db", motif_db),
                      ("--genome-fasta", fasta or None)):
        if val:
            args.append(f"{flag} {shlex.quote(str(val))}")
    cmd = container_exec(CFG, image,
                         f"bash {mount}/_lib/run_postanalysis.sh " + " ".join(args), gpu=False)
    res = ex.run(cmd, timeout=1800)
    stats_path = f"{run_dir}/postanalysis/stats.json"
    out: dict[str, Any] = {
        "ok": res.ok,
        "run_dir": run_dir,
        "stats_path": stats_path,
        "assay": assay_resolved or None,
        "input_source": chosen["source"],
        "input_path": chosen["path"],
        "artifact": chosen.get("artifact"),
        "qc_stage": staged["directory"],
        "verified": False,
        "log": (res.stdout or ""),
    }
    if not res.ok:
        out["error"] = (res.stderr or res.stdout)
        return out
    got = ex.read_file(stats_path, max_bytes=None)
    if not (got.ok and got.stdout.strip()):
        out["ok"] = False
        out["error"] = f"missing or empty artifact: {stats_path}"
        return out
    try:
        out["stats"] = json.loads(got.stdout)
        out["verified"] = True
    except json.JSONDecodeError:
        out["ok"] = False
        out["error"] = f"unreadable stats.json: {stats_path}"
        out["stats_raw"] = got.stdout
    return out


@mcp.tool()
def check_footprint_quality(run_dir: str, fail_on_qc: bool = False) -> dict[str, Any]:
    """Sanity-check caller footprints (count, width, BED format, scores).

    Runs ``footprint_qc_cli.py`` in biotools on ``{run_dir}/footprints.bed`` and
    writes/updates ``footprints.summary.json`` → ``qc``. Catches common failures
    such as ACCESS-ATAC 1–3 bp fragment calls, empty BED, or missing column-5 scores.

    This is fast metadata QC only. For specificity vs matched controls, use
    ``analyze_footprints`` (Tn5: cut density; deaminase: centre/flank C→T edit rate).

    Args:
        run_dir: finished caller output directory.
        fail_on_qc: when true, tool ``ok`` is false if ``qc.status`` is ``fail``.
    """
    if not is_safe_path(run_dir):
        return {"ok": False, "error": f"unsafe run_dir: {run_dir}"}
    import secrets

    from .execution_entry import note_execution
    from .task_plan import apply_qc_stage, qc_read_arguments, resolve_qc_input

    bound_plan = _active_frozen_plan()
    if isinstance(bound_plan, dict) and not isinstance(bound_plan.get("workflow"), dict):
        return note_execution("check_footprint_quality", bound_plan)
    chosen = resolve_qc_input(bound_plan if isinstance(bound_plan, dict) else None, run_dir)
    if not chosen.get("ok"):
        return note_execution("check_footprint_quality", chosen)
    authorized = str(chosen["path"])
    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {
            "ok": False,
            "failed": False,
            "executed": False,
            "needs_input": ["biotools_image"],
            "ask": "Which biotools image should check footprint quality? helper_images.biotools is empty.",
        }

    ex = _executor()
    staged = apply_qc_stage(ex, authorized, token=secrets.token_hex(8))
    if not staged.get("ok"):
        return note_execution("check_footprint_quality", {
            **staged,
            "input_source": chosen.get("source"),
            "input_path": chosen.get("path"),
            "artifact": chosen.get("artifact"),
            "verified": False,
        })
    run_dir = staged["directory"]
    authorized = staged["bed"]

    mount = CFG.execution.drivers_mount.rstrip("/")
    flags = " --fail-on-qc" if fail_on_qc else ""
    cmd = container_exec(
        CFG,
        image,
        f"python3 {mount}/_lib/footprint_qc_cli.py {qc_read_arguments('check', authorized, run_dir)}{flags}",
        gpu=False,
    )
    res = ex.run(cmd, timeout=600, effect=False)
    summary_path = f"{run_dir}/footprints.summary.json"
    out: dict[str, Any] = {
        "ok": res.ok,
        "run_dir": run_dir,
        "summary_path": summary_path,
        "log": (res.stdout or ""),
    }
    got = ex.read_file(summary_path, max_bytes=None)
    if got.ok and got.stdout.strip():
        try:
            summary = json.loads(got.stdout)
            out["summary"] = summary
            out["qc"] = summary.get("qc")
        except json.JSONDecodeError:
            out["parse_error"] = "footprints.summary.json is not valid JSON"
    qc_status = (out.get("qc") or {}).get("status")
    if qc_status == "fail" and fail_on_qc:
        out["ok"] = False
        out["error"] = "footprint QC failed — see qc.issues in summary"
    elif not res.ok:
        out["ok"] = False
        out["error"] = (res.stderr or res.stdout)
    else:
        out["ok"] = True
        if qc_status == "warn":
            out["warning"] = "footprint QC reported warnings — see qc.issues"
    local_bed = Path(run_dir) / "footprints.bed"
    if local_bed.is_file():
        from .chromosome_gate import check_local_inputs, load_stored_report, supplement_report

        stored = load_stored_report(run_dir)
        fresh = check_local_inputs(
            footprint_bed=str(local_bed),
            genome_confirmation="missing",
            require_reference=False,
        )
        chrom_report, chrom_blocked = supplement_report(stored, fresh)
        if chrom_report:
            out["chromosome_compatibility"] = chrom_report
            if chrom_blocked and fail_on_qc:
                reasons = (chrom_report.get("result_check") or {}).get("block_reasons") or chrom_report.get("block_reasons") or []
                out["ok"] = False
                out["needs_confirmation"] = True
                out["error"] = "chromosome names or lengths do not match: " + "; ".join(str(item) for item in reasons)
                out["ask"] = (
                    "The chromosome names, reference lengths, or coordinates do not match. "
                    "Confirm this report and change the inputs. The result is not accepted until they agree."
                )
    out["input_source"] = chosen["source"]
    out["input_path"] = chosen["path"]
    out["artifact"] = chosen.get("artifact")
    out["qc_stage"] = staged["directory"]
    out["verified"] = bool(out.get("ok"))
    return note_execution("check_footprint_quality", out)


@mcp.tool()
def list_benchmark_datasets(profile: str | None = None) -> dict[str, Any]:
    """List benchmark datasets by profile, and whether they are staged on the exec host.

    Profiles (align with published benchmark tracks):
      * main — ENCODE bulk libraries with ChIP GT (published AUPRC axis)
      * scbenchmark — BMMC pe_bulk cell types (GWAS; no ChIP AUPRC)
      * naked — SRA naked-DNA controls (evaluate vs K562 ChIP)
      * scATAC — cell-line GEO fragments + ENCODE peaks (K562_scATAC_1, GM12878_scATAC)
      * deaminase — FOODIE bulk FASTQ (K562_deaminase, GM12878_deaminase; portal + optional peaks)

    Main datasets use ENCODE @@download URLs. scbenchmark / naked use Zenodo / ENA
    paths from config. ``ready`` is probed on the *execution host* (SSH/local
    backend) in one batched ``test -e`` — not on the MCP client's laptop.

    Args:
        profile: optional filter — main | scbenchmark | naked (alias: bmmc).
    """
    if profile is not None:
        p = normalize_profile(profile)
        if p not in PROFILES:
            return {"ok": False, "error": f"unknown profile '{profile}'; "
                    f"choose from {', '.join(sorted(PROFILES))}"}
        profile = p
    from .fimo_staging import fimo_cache_ready
    from .reference_path_audit import effective_fimo_root, paths_to_probe as ref_paths_to_probe

    probe_paths = collect_probe_paths(CFG, profile=profile)
    probe_paths.extend(ref_paths_to_probe(CFG))
    exists_map = _exec_exists_map(probe_paths)
    rows = dataset_table(CFG, profile=profile, exists=exists_map)
    eff_fimo = effective_fimo_root(
        CFG, exists=lambda p: exists_map.get(p, False),
    )
    gt = {
        "chip_bed": CFG.chip_bed_map,
        "fimo_root": eff_fimo or CFG.fimo_root,
        "tf_list": CFG.tf_list,
    }
    have_gt = {}
    for k, v in gt.items():
        if k == "fimo_root":
            have_gt[k] = bool(eff_fimo) and fimo_cache_ready(
                eff_fimo, exists=lambda p: exists_map.get(p, False),
            )
        elif isinstance(v, dict):
            have_gt[k] = any(exists_map.get(str(p), False) for p in v.values() if p)
        else:
            have_gt[k] = bool(v) and exists_map.get(str(v), False)
    reps = scbenchmark_replicates(CFG)
    return {"ok": True, "profile": profile or "all", "datasets": rows,
            "scbenchmark_replicates": reps if profile in (None, "scbenchmark") else None,
            "data_dir": CFG.benchmark_data_dir or None,
            "ground_truth": gt, "ground_truth_present": have_gt,
            "scoring_possible": all(have_gt.values()),
            "probed_on": "execution_host",
            "n_paths_probed": len(exists_map),
            "note": None}


@mcp.tool()
@auxiliary_tool("reference_fetch")
def fetch_benchmark_data(dataset: str, confirm_workdir: bool = False,
                         confirm_create_dirs: bool = False,
                         skip_workdir_check: bool = False,
                         confirm_download: bool = False,
                         verify_md5: bool | None = None,
                         decompress_peaks: bool | None = None,
                         confirm_download_complete: bool = False,
                         auto_preprocess: bool = False,
                         preprocess_submit: bool = False,
                         preprocess_out_name: str | None = None,
                         caller: str | None = None,
                         record_checksums: bool = True) -> dict[str, Any]:
    """Download a benchmark dataset's BAM and peaks from ENCODE if not already here.

    Files land in benchmark_data_dir named by accession and are not re-fetched.
    In SSH mode the selected executor downloads, checks, and decompresses them.
    Downloads go to a .part file and are renamed on success, so an interrupted
    transfer is never mistaken for a complete file.

    Skips files that already exist under benchmark_data_dir. Large BAM downloads can
    take tens of minutes; MCP client deadlines (~60–120s) may kill the call
    early even though the server-side curl timeout is 3600s — prefer running
    fetch outside the MCP client or with an increased client timeout when needed.

    Args:
        dataset: a name from list_benchmark_datasets (e.g. "K562_ATAC").
        confirm_workdir: user confirmed runs_root / benchmark_data_dir parent.
        skip_workdir_check: automation only.
        verify_md5: override config ``benchmark_fetch.verify_md5`` (default true).
        decompress_peaks: override ``benchmark_fetch.decompress_peaks``; when true,
            fetched ``*.bed.gz`` peaks are gunzipped to ``*.bed`` beside the cache.
        confirm_download: the user agreed to download this named input before the
            plan sign-off. That agreement also covers the finished-download check.
            It does not confirm workdir, directory creation, or the rest of the plan.
        confirm_download_complete: after fetch, user confirmed automated size/md5
            checks (``verify_benchmark_download``) before prep continues.
            Omitted when ``confirm_download`` is the early input download.
        auto_preprocess: after a successful fetch, attach a ``preprocess_plan`` from
            ``plan_benchmark_preprocess`` (profile + file-type aware).
        preprocess_submit: when ``auto_preprocess`` is true, also submit the first
            pending prep job via ``run_benchmark_preprocess``.
        preprocess_out_name: run directory for prep jobs (default ``prep_<dataset>``).
        caller: optional caller name (shapes deaminase / pseudo-cutsite prep order).
        record_checksums: write ``<file>.md5`` / ``<file>.sha256`` beside each input
            (including ones already on the host and left untouched) so later runs
            can compare against that baseline. Set false to skip the extra hashing.
    """
    from .operation_auth import effect_refused
    from .request_plan import current_request_plan

    if confirm_download or preprocess_submit:
        blocked_effect = effect_refused("fetch_benchmark_data")
        if blocked_effect:
            return blocked_effect
    bound_plan = current_request_plan() or {}
    early_download = bool(confirm_download) and not bound_plan.get("confirmed")
    if not early_download:
        blocked = _setup_gate("fetch_benchmark_data")
        if blocked:
            return blocked
        wd = _workdir_gate(
            CFG, confirm=confirm_workdir, skip=skip_workdir_check, stage="fetch_benchmark_data",
        )
        if wd:
            return wd
    if not CFG.benchmark_data_dir:
        return {"ok": False, "error": "set benchmark_data_dir in the config first"}
    ex = _executor()
    if not early_download:
        touch = touch_workspace_dirs(
            CFG, ex, confirm_create_dirs=confirm_create_dirs, stage="fetch_benchmark_data",
        )
        if touch:
            return touch
    # Existence, download, and the post-download audit stay on the execution host.
    probe_paths = collect_probe_paths(CFG)
    exists_map, probe_error = execution_exists_map(CFG, ex, probe_paths)
    if probe_error:
        return {
            "ok": False,
            "error": probe_error,
            "dataset": dataset,
            "executor_id": remote_executor_id(ex.cfg),
        }
    fetch_opts = {
        "verify_md5": verify_md5,
        "decompress_peaks": decompress_peaks,
    }
    remote = str(CFG.execution.mode) == "ssh"
    r = resolve_dataset(
        CFG, dataset, fetch=True, exists=exists_map, fetch_opts=fetch_opts,
        executor=ex if remote else None,
    )
    exists_map, probe_error = execution_exists_map(CFG, ex, probe_paths)
    if probe_error:
        return {
            "ok": False,
            "error": probe_error,
            "dataset": dataset,
            "executor_id": remote_executor_id(ex.cfg),
            **r.as_dict(),
        }
    verification = _inspect_dataset_downloads(
        CFG, dataset, exists=exists_map, executor=ex, record_checksums=record_checksums,
    )
    out: dict[str, Any] = {"ok": r.ok, **r.as_dict(), "download_verification": verification}
    if verification.get("complete") and record_checksums:
        out["recorded_checksums"] = _recorded_checksums_summary(verification)
    if not verification.get("complete"):
        out["ok"] = False
        out["error"] = "download failed integrity checks — fix files before prep"
        out["next"] = verification.get("next")
        return out
    if (
        not early_download
        and asks("download_complete")
        and not confirmation_satisfied("download_complete", confirm_download_complete)
    ):
        out["ok"] = False
        out["needs_confirmation"] = True
        out["error"] = "downloads verified — confirm complete before prep"
        out["next"] = verification.get("next")
        return out
    if early_download:
        out["input_download_only"] = True
        out["next"] = (
            "The named inputs are downloaded. Use them for caller judgment and "
            "time estimates, then list the remaining confirmation items in one plan. "
            "One agreement covers that plan. Do not start preparation from this download."
        )
        return out
    if auto_preprocess:
        oname = preprocess_out_name or f"prep_{dataset}"
        prep = plan_benchmark_preprocess(
            dataset=dataset,
            caller=caller,
            out_name=oname,
            save_plan=True,
            confirm_workdir=confirm_workdir,
            skip_workdir_check=skip_workdir_check,
            confirm_create_dirs=confirm_create_dirs,
        )
        out["preprocess_plan"] = prep
        if preprocess_submit and prep.get("execution", {}).get("next_step"):
            submitted = run_benchmark_preprocess(
                dataset=dataset,
                caller=caller,
                out_name=preprocess_out_name,
                submit=True,
                submit_all=False,
                confirm_workdir=confirm_workdir,
                skip_workdir_check=skip_workdir_check,
                confirm_create_dirs=confirm_create_dirs,
            )
            out["preprocess_submit"] = submitted
    return out


@mcp.tool()
def verify_benchmark_download(
    dataset: str,
    confirm_download_complete: bool = False,
    confirm_workdir: bool = False,
    skip_workdir_check: bool = False,
    record_checksums: bool = True,
) -> dict[str, Any]:
    """Check benchmark files on the execution host (size / md5 / no .part).

    Run after ``fetch_benchmark_data`` or manual staging. Show ``files`` and
    ``issues`` to the user, then re-call with ``confirm_download_complete=True``
    before ``plan_benchmark_preprocess`` / ``run_benchmark_preprocess``.

    When the inputs are already on the cluster (nothing to download), set
    ``record_checksums=True`` (default) to write ``<file>.md5`` / ``<file>.sha256``
    beside each input and return them under ``recorded_checksums`` — that is the
    baseline later runs compare against. Hashing reads each file in full, so pass
    ``record_checksums=False`` for a size-only audit.
    """
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="verify_benchmark_download",
    )
    if wd:
        return wd
    exists_map = _exec_exists_map(collect_probe_paths(CFG))
    plan = _plan_download_verification(
        CFG,
        dataset,
        exists=exists_map,
        executor=_executor(),
        confirm_download_complete=confirm_download_complete,
        record_checksums=record_checksums,
    )
    return {
        "ok": plan.get("ok") is True,
        **plan,
    }


def _persist_preprocess_plan(
    run_dir: str,
    plan: dict[str, Any],
    *,
    checkpoint_event: str | None = None,
    checkpoint_step: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write plan, state, progress, and checkpoints under ``run_dir``."""
    return persist_preprocess_artifacts(
        _executor(),
        run_dir,
        plan,
        checkpoint_event=checkpoint_event,
        checkpoint_step=checkpoint_step,
    )


@mcp.tool()
def plan_benchmark_preprocess(
    dataset: str,
    caller: str | None = None,
    out_name: str | None = None,
    downsample_pct: int = 100,
    downsample_seed: int = 0,
    save_plan: bool = True,
    confirm_workdir: bool = False,
    confirm_create_dirs: bool = False,
    skip_workdir_check: bool = False,
    replan: bool = False,
    confirm_download_complete: bool = False,
) -> dict[str, Any]:
    """Plan **all** upstream prep steps for a catalog dataset (full roadmap).

    Returns ``execution.roadmap`` with every step (auto prep + manual
    ``prepare_run_handoff``). When ``save_plan=True`` (default), writes
    ``benchmark_preprocess_plan.json`` under the prep run dir so
    ``run_benchmark_preprocess`` executes **one step at a time** against the
    frozen plan without replanning.

    Uses ``post_process`` tags, FASTQ vs fragments, and ``plan_prep_chain`` order.
    Does not submit Slurm jobs.
    """
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="plan_benchmark_preprocess",
    )
    if wd:
        return wd
    dl_gate = _download_complete_gate(
        dataset=dataset,
        confirm_download_complete=confirm_download_complete,
        stage="plan_benchmark_preprocess",
    )
    if dl_gate:
        return dl_gate
    exists_map = _exec_exists_map(collect_probe_paths(CFG))
    oname = out_name or f"prep_{dataset}"
    run_dir = _run_dir(oname)
    ex = _executor()
    if save_plan and not replan:
        plan, source = resolve_plan_for_run(
            CFG, dataset, prep_run_dir=run_dir, exists=exists_map, caller=caller,
            replan=False, ex=ex, out_name=oname,
            downsample_pct=downsample_pct, downsample_seed=downsample_seed,
        )
        if source == "saved":
            plan["plan_source"] = "saved"
            plan["run_dir"] = run_dir
            return plan
    plan, source = resolve_plan_for_run(
        CFG, dataset, prep_run_dir=run_dir, exists=exists_map, caller=caller,
        replan=True, ex=ex,
        out_name=oname, downsample_pct=downsample_pct, downsample_seed=downsample_seed,
    )
    plan["plan_source"] = source
    if save_plan:
        if confirm_create_dirs:
            touch = touch_workspace_dirs(
                CFG, _executor(), confirm_create_dirs=True,
                stage="plan_benchmark_preprocess",
            )
            if touch:
                return touch
        persisted = _persist_preprocess_plan(
            run_dir, plan, checkpoint_event="planned",
        )
        if not persisted.get("ok"):
            return {"ok": False, "error": persisted.get("error"), "run_dir": run_dir, **plan}
        plan["execution"]["plan_path"] = persisted["plan_path"]
        plan["execution"]["state_path"] = persisted["state_path"]
        plan["execution"]["progress_path"] = persisted.get("progress_path")
        plan["execution"]["checkpoints_dir"] = f"{run_dir}/checkpoints"
    plan["run_dir"] = run_dir
    return plan


@mcp.tool()
@managed_science_tool("preprocess")
def run_benchmark_preprocess(
    dataset: str,
    caller: str | None = None,
    out_name: str | None = None,
    submit: bool = False,
    submit_all: bool = False,
    ensure_image: bool = True,
    confirm_workdir: bool = False,
    confirm_create_dirs: bool = False,
    skip_workdir_check: bool = False,
    replan: bool = False,
    confirm_download_complete: bool = False,
) -> dict[str, Any]:
    """Execute **one** step from a saved preprocess plan (call repeatedly).

    Call ``plan_benchmark_preprocess(..., save_plan=True)`` first to freeze the
    full ``execution.roadmap``. Each run loads that plan, refreshes ``done``
    from output files, submits the next eligible auto step, and updates state.
    Set ``replan=True`` only to intentionally replace the saved plan.

    Args:
        dataset: name from ``list_benchmark_datasets``.
        caller: used only when ``replan=True``.
        out_name: prep run directory under ``runs_root``.
        submit: preview (False) or submit to Slurm (True).
        submit_all: submit every currently eligible pending step (default one).
        ensure_image: pull container before submit.
        replan: rebuild plan instead of using ``benchmark_preprocess_plan.json``.
    """
    blocked = _setup_gate("run_benchmark_preprocess")
    if blocked:
        return blocked
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="run_benchmark_preprocess",
    )
    if wd:
        return wd
    dl_gate = _download_complete_gate(
        dataset=dataset,
        confirm_download_complete=confirm_download_complete,
        stage="run_benchmark_preprocess",
    )
    if dl_gate:
        dl_gate["run_dir"] = _run_dir(out_name or f"prep_{dataset}")
        return dl_gate
    oname = out_name or f"prep_{dataset}"
    run_dir = _run_dir(oname)
    exists_map = _exec_exists_map(collect_probe_paths(CFG))
    ex = _executor()
    plan, plan_source = resolve_plan_for_run(
        CFG, dataset, prep_run_dir=run_dir, exists=exists_map, caller=caller,
        replan=replan, ex=ex, out_name=oname,
    )
    if plan_source == "fresh" and not replan:
        return {
            "ok": False,
            "error": (
                "No saved preprocess plan — call plan_benchmark_preprocess(..., "
                "save_plan=True) first to build the full execution.roadmap."
            ),
            "run_dir": run_dir,
        }
    plan["plan_source"] = plan_source
    if not submit:
        return {"ok": plan.get("ok", False), "preview": True, "run_dir": run_dir, **plan}

    touch = touch_workspace_dirs(
        CFG, _executor(), confirm_create_dirs=confirm_create_dirs,
        stage="run_benchmark_preprocess",
    )
    if touch:
        return touch

    jobs: list[dict[str, Any]] = []
    max_rounds = 99 if submit_all else 1
    for _ in range(max_rounds):
        sync_step_statuses_from_disk(plan, exists_map)
        step = next_auto_step(plan)
        if not step:
            break
        try:
            reg_stage, kwargs, artifacts = build_prep_submission(
                CFG, step, run_dir=run_dir, dataset=dataset,
            )
        except ValueError as e:
            return {"ok": False, "error": str(e), "run_dir": run_dir, "plan": plan}
        spec = build_prep_spec(CFG, reg_stage, **kwargs)
        res = _submit_prep_spec(
            spec, run_dir, stage=reg_stage, submit=True, ensure_image=ensure_image,
            artifacts=artifacts,
        )
        jobs.append({"step_id": step["step_id"], "stage": step["stage"], **res})
        if not res.get("ok"):
            return {"ok": False, "run_dir": run_dir, "plan": plan, "jobs": jobs}
        mark_step_submitted(plan, int(step["step_id"]), res.get("job_id"))
        _persist_preprocess_plan(
            run_dir,
            plan,
            checkpoint_event="submitted",
            checkpoint_step=step,
        )
        if not submit_all:
            break

    sync_step_statuses_from_disk(plan, exists_map)
    plan["execution"] = execution_summary(plan, prep_run_dir=run_dir)
    persisted = _persist_preprocess_plan(run_dir, plan)
    if not persisted.get("ok"):
        return {"ok": False, "error": persisted.get("error"), "run_dir": run_dir, "jobs": jobs}

    return {
        "ok": plan.get("ok", True) and all(j.get("ok") for j in jobs),
        "run_dir": run_dir,
        "plan_source": plan_source,
        "execution": plan["execution"],
        "progress_path": persisted.get("progress_path"),
        "jobs": jobs,
        "next": plan.get("next"),
    }


@mcp.tool()
def preprocess_health(
    dataset: str | None = None,
    out_name: str | None = None,
    prep_run_dir: str | None = None,
) -> dict[str, Any]:
    """Progress bars + checkpoint summary for benchmark preprocess.

    Reads ``preprocess_progress.json`` and ``checkpoints/`` under the prep run
    dir (same tree as ``plan_benchmark_preprocess(..., save_plan=True)``).
    Refreshes step ``done`` status from output files on the execution host.
    """
    if prep_run_dir:
        run_dir = prep_run_dir.strip().rstrip("/")
    elif out_name or dataset:
        oname = out_name or (f"prep_{dataset}" if dataset else "")
        run_dir = _run_dir(oname)
    else:
        return {"ok": False, "error": "provide dataset, out_name, or prep_run_dir"}
    exists_map = _exec_exists_map(collect_probe_paths(CFG))
    return assess_preprocess_health(CFG, _executor(), run_dir, exists_map=exists_map)


def verify_pipeline_gitlab() -> dict[str, Any]:
    """Check bundled benchmark/pipeline on the execution host (GitLab optional).

    ``ok`` when marker files exist under ``paths.pipeline_repo`` (default: staged
    ``vendor/benchmark_pipeline`` copy). Reports ``git ls-remote`` when online but
    does not require GitLab for prep delegation.
    """
    return _verify_pipeline_gitlab_access(CFG, _executor())


def _benchmark_on_resolved(
    *,
    caller: str,
    ds: Any,
    dataset: str,
    out_name: str | None,
    run_evaluate: bool,
    run_gwas: bool,
    sumstats: str | None,
    gwas_n: int | None,
    trait_id: str | None,
    pip_bed: str | None,
    footprint_dir: str | None,
    submit: bool,
    extra: dict[str, str] | None,
    ensure_image: bool,
    require_motif_for_profile: bool = False,
    confirm_workdir: bool = False,
    skip_workdir_check: bool = False,
    use_pipeline: bool | None = None,
    downsample_pct: int | None = None,
    seed: int | None = None,
    pipeline_phase: str | None = None,
    pipeline_mode: str = "run",
    hint_tool: str | None = None,
    pipeline_args: list[str] | None = None,
    profile: str | None = None,
    resume_from: str | None = None,
) -> dict[str, Any]:
    """Shared DAG builder for main / scbenchmark / naked benchmark tools."""
    caller = _canon_registry_name(_registry(), caller)
    name = out_name or f"{caller}_{dataset}".replace("/", "_")
    reported_profile = profile or getattr(ds, "profile", None) or "main"
    prof = reported_profile
    dataset_spec = (CFG.benchmark_datasets or {}).get(dataset) or {}
    use_pipe, pipe_skip = should_use_pipeline_runner(
        CFG, caller=caller, use_pipeline=use_pipeline, run_gwas=run_gwas,
    )
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    build = explicit_genome_build(str((extra or {}).get("genome") or ""))
    if not build:
        return genome_clarification_needed()
    extra = _extra_with_genome(extra, build)
    installed = explicit_genome_build(CFG.genome)
    if use_pipe and installed and build != installed:
        return {
            "ok": False,
            "genome": build,
            "error": (
                f"The pipeline benchmark runner uses the installed reference {installed}. "
                f"Pass use_pipeline=False to build the MCP composite job for {build}."
            ),
        }
    if use_pipe:
        if submit:
            wd = _workdir_gate(
                CFG, confirm=confirm_workdir, skip=skip_workdir_check, stage="benchmark",
            )
            if wd:
                return wd
        phase = pipeline_phase
        slug = runner_slug_for_caller(caller)
        if slug:
            try:
                phase = phase_for_evaluate_request(
                    slug, pipeline_mode, phase, run_evaluate=run_evaluate,
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        ex = _executor()
        from .chromosome_gate import check_local_inputs, execution_block
        from .genome_refs import resolve_genome_build

        _pipe_build, pipe_fasta, pipe_sizes = resolve_genome_build(CFG, build)
        pipe_info = get_caller(_registry(), caller)
        pipe_ref = bool(
            (pipe_fasta and Path(str(pipe_fasta)).is_file())
            or (pipe_sizes and Path(str(pipe_sizes)).is_file())
            or (pipe_fasta and Path(str(pipe_fasta) + ".fai").is_file())
        )
        pipe_chrom = check_local_inputs(
            genome=build,
            genome_confirmation="confirmed",
            bam=ds.bam,
            peaks=ds.peaks,
            fasta=pipe_fasta,
            chrom_sizes=pipe_sizes,
            caller=caller,
            caller_profile=pipe_info.get("chromosome_profile") if isinstance(pipe_info, dict) else None,
            require_reference=pipe_ref,
        )
        pipe_blocked = execution_block(pipe_chrom)
        if pipe_blocked:
            pipe_blocked["submitted"] = False
            pipe_blocked["executed"] = False
            return pipe_blocked
        pipe_res = submit_pipeline_benchmark(
            CFG,
            ex,
            caller=caller,
            dataset=dataset,
            dataset_spec=dataset_spec,
            bam=ds.bam,
            peaks=ds.peaks,
            assay=ds.assay,
            out_name=name,
            submit=submit,
            downsample_pct=downsample_pct,
            seed=seed,
            phase=phase,
            mode=pipeline_mode,
            hint_tool=hint_tool,
            pipeline_args=pipeline_args,
            profile=profile,
        )
        if pipe_res.get("ok") or pipe_res.get("preview"):
            pipe_res.setdefault("profile", reported_profile)
            if pipe_chrom:
                pipe_res["chromosome_compatibility"] = pipe_chrom
            if run_gwas:
                pipe_res["gwas_implementation"] = "original_runner"
                pipe_res["gwas_order"] = (
                    "The original benchmark runner runs first. Its own post-motif "
                    "LDSC and g-chromVAR steps follow when that runner defines them. "
                    "MCP composite finemap, ldsc, and gchromvar drivers are not used "
                    "on this path."
                )
            pipe_res["pipeline_compatibility"] = (
                "This job used the explicit pipeline runner. The default backend "
                "is independent and does not call runners/run_*."
            )
            return pipe_res
        return pipe_res
    if pipeline_checkout_block(pipe_skip, use_pipeline) or (pipe_skip and use_pipeline is True):
        return {"ok": False, "error": f"pipeline runner unavailable: {pipe_skip}"}

    if submit:
        wd = _workdir_gate(
            CFG, confirm=confirm_workdir, skip=skip_workdir_check, stage="benchmark",
        )
        if wd:
            return wd
    if run_gwas and not sumstats:
        return {"ok": False, "error": "run_gwas=True requires sumstats=... "
                "(or call run_ldsc / run_gwas tools separately)"}
    if run_gwas and not pip_bed and gwas_n is None:
        return {"ok": False, "error": "run_gwas=True without pip_bed requires gwas_n"}

    res: dict[str, Any] = {
        "ok": True,
        "caller": caller,
        "dataset": ds.as_dict(),
        "profile": reported_profile,
        "backend": "mcp_composite",
        "out_name": name,
        "stages": [],
    }
    if getattr(ds, "warnings", None):
        res["dataset_warnings"] = list(ds.warnings)
    if pipe_skip:
        res["pipeline_skip_reason"] = pipe_skip

    caller_dir = _run_dir(name)
    caller_info = get_caller(_registry(), caller)
    mc_resolved = resolve_method_config(caller, {})
    caller_spec, build_err = _build_caller_spec_safe(
        CFG, caller_info, caller, outdir=caller_dir, bam=ds.bam, peaks=ds.peaks,
        assay=ds.assay, sample=name, extra=extra,
        method_values=mc_resolved.get("values"),
    )
    if build_err is not None:
        build_err.update({
            "caller": caller,
            "preview": not submit,
            "submitted": False,
            "executed": False,
        })
        return {**res, **build_err}
    env_body = confirmed_env(caller)
    if env_body:
        caller_spec.files[f"{caller_dir}/method_config.env"] = env_body
        caller_spec.warnings.insert(0, "method-config: catalog defaults")
    if not resume_from:
        import hashlib
        from .task_continuation import bound_task_id

        ident = {
            "task_id": bound_task_id(),
            "executor_id": remote_executor_id(CFG.execution) or "local",
            "caller": caller,
            "input_fingerprint": hashlib.sha256(json.dumps({
                "bam": ds.bam, "peaks": ds.peaks, "genome": build, "caller": caller,
            }, sort_keys=True).encode()).hexdigest(),
        }
        caller_spec.files[f"{caller_dir}/execution_identity.json"] = (
            json.dumps(ident, indent=2) + "\n"
        )
    stage_specs: list[tuple[str, str, JobSpec]] = [("caller", caller_dir, caller_spec)]

    scoring_available = bool(run_evaluate and ds.chip_bed)
    if run_evaluate and not ds.chip_bed:
        res["scoring"] = "unavailable"
        res["warnings"] = list(ds.notes) + list(getattr(ds, "warnings", []) or []) + [
            "The caller can run, but no ChIP ground truth is present for "
            f"{ds.sample}, so AUPRC against the published benchmark cannot be "
            "computed. Comparing this run to another run of the same dataset is "
            "still valid; comparing it to the published numbers is not."]

    bound_plan = _active_frozen_plan()
    if isinstance(bound_plan, dict) and not isinstance(bound_plan.get("workflow"), dict):
        return {**res, **bound_plan, "preview": True, "submitted": False, "executed": False}
    formal = isinstance(bound_plan, dict)
    need_motif = scoring_available or run_gwas or require_motif_for_profile
    motif_dir = _run_dir(f"{name}_motif")
    if need_motif:
        motif_stage = motif_stage_for_caller(caller)
        motif_kwargs: dict[str, Any] = {
            "outdir": motif_dir,
            "chip_bed": ds.chip_bed,
        }
        if motif_stage == "motif_import":
            motif_kwargs["label_mode"] = native_label_mode_for_caller(caller)
            motif_kwargs["caller"] = caller
        motif_kwargs["extra"] = {"genome": build}
        if formal:
            binding = _formal_downstream_contract(motif_stage)
            if not isinstance(binding, dict) or not binding.get("ok") or binding.get("skipped"):
                need_motif = False
                res["motif_blocked"] = binding or {"ok": False, "lifecycle": "BLOCKED", "artifact": "caller.footprints"}
            else:
                motif_kwargs["footprint_bed"] = binding["argv"]["footprint_bed"]
                motif_kwargs["contract"] = binding
        else:
            motif_kwargs["footprint_bed"] = f"{caller_dir}/footprints.bed"
        if need_motif:
            motif_spec = build_downstream_spec(CFG, motif_stage, **motif_kwargs)
            stage_specs.append((motif_stage, motif_dir, motif_spec))
            res["motif_stage"] = motif_stage
            res["motif_input"] = motif_kwargs.get("footprint_bed")

    ann_row = None
    if formal:
        ann_binding = _formal_downstream_contract("annotation")
        if isinstance(ann_binding, dict) and ann_binding.get("ok") and not ann_binding.get("skipped"):
            ann_spec = build_downstream_spec(
                CFG, "annotation", outdir=caller_dir,
                footprint_bed=ann_binding["argv"]["footprint_bed"], caller=caller,
                contract=ann_binding,
            )
            ann_row = ("annotation", caller_dir, ann_spec)
            res["annotation_input"] = ann_binding["argv"]["footprint_bed"]
        else:
            res["annotation_blocked"] = ann_binding or {"ok": False, "lifecycle": "BLOCKED", "artifact": "caller.footprints"}
    else:
        ann_spec = build_downstream_spec(
            CFG, "annotation", outdir=caller_dir,
            footprint_bed=f"{caller_dir}/footprints.bed", caller=caller,
        )
        ann_row = ("annotation", caller_dir, ann_spec)
    import sys as _sys
    _lib = Path(__file__).resolve().parent.parent / "drivers" / "_lib"
    if str(_lib) not in _sys.path:
        _sys.path.insert(0, str(_lib))
    from motif_annotation import capability_for
    _cap = capability_for(caller) or {}
    if ann_row is not None:
        if _cap.get("association") == "fimo_stage" and need_motif:
            stage_specs.append(ann_row)
        else:
            stage_specs.insert(1, ann_row)

    if scoring_available:
        eval_dir = _run_dir(f"{name}_eval")
        eval_filters = evaluate_filter_defaults_for_caller(caller)
        gt_extra: dict[str, str] = {}
        gt_resolved = _plan_evaluate_ground_truth(
            CFG, cell_line=ds.sample if ds.sample in ("K562", "GM12878") else None,
            chip_bed=ds.chip_bed,
        ).get("resolved") or {}
        gt_extra["genome"] = build
        if gt_resolved.get("cache_root"):
            gt_extra["cache_root"] = str(gt_resolved["cache_root"])
        if gt_resolved.get("tf_list"):
            eval_tf_list = str(gt_resolved["tf_list"])
        else:
            eval_tf_list = None
        eval_kwargs: dict[str, Any] = {
            "outdir": eval_dir,
            "annotations": f"{caller_dir}/annotation/{ANNOTATIONS_NAME}",
            "chip_bed": ds.chip_bed,
            "caller": caller,
            "peaks": ds.peaks,
            "extra": gt_extra,
        }
        evaluate_ready = True
        if formal:
            evaluate_binding = _formal_downstream_contract("evaluate")
            if not isinstance(evaluate_binding, dict) or not evaluate_binding.get("ok") or evaluate_binding.get("skipped"):
                evaluate_ready = False
                res["evaluate_blocked"] = evaluate_binding or {"ok": False, "lifecycle": "BLOCKED", "artifact": "motif.scored_bed"}
            else:
                eval_kwargs["footprint_bed"] = evaluate_binding["argv"]["footprint_bed"]
                eval_kwargs["contract"] = evaluate_binding
        else:
            eval_kwargs["footprint_bed"] = f"{motif_dir}/{SCORED_BED_NAME}"
        if eval_tf_list:
            eval_kwargs["tf_list"] = eval_tf_list
        if eval_filters.get("filter_peaks"):
            eval_kwargs["filter_peaks"] = "1"
        if eval_filters.get("min_score") is not None:
            eval_kwargs["min_score"] = str(eval_filters["min_score"])
        if evaluate_ready:
            eval_spec = build_downstream_spec(CFG, "evaluate", **eval_kwargs)
            stage_specs.append(("evaluate", eval_dir, eval_spec))
        res["metrics_path"] = f"{eval_dir}/metrics.json"
        res["evaluate_filters"] = eval_filters

    if run_gwas:
        gwas_notes = _append_gwas_stages(
            stage_specs, name=name,
            footprint_bed=f"{motif_dir}/{SCORED_BED_NAME}",
            peaks=ds.peaks, sumstats=sumstats, gwas_n=gwas_n,
            trait_id=trait_id, pip_bed=pip_bed, footprint_dir=footprint_dir,
            extra=extra)
        res["gwas_notes"] = gwas_notes
        if any(label == "finemapping" for label, _d, _s in stage_specs):
            res["pip_bed"] = f"{_run_dir(f'{name}_finemap')}/pip.bed"
        elif pip_bed:
            res["pip_bed"] = pip_bed

    if resume_from:
        if resume_from != "annotation":
            return {**res, "ok": False, "preview": True, "submitted": False, "executed": False,
                    "error": f"unsupported resume stage {resume_from!r}"}
        import hashlib
        from .annotation_resume import RESUME_NAME, plan_annotation_resume, slice_from_annotation
        from .task_continuation import bound_task_id

        fingerprint = hashlib.sha256(json.dumps({
            "bam": ds.bam, "peaks": ds.peaks, "genome": build, "caller": caller,
        }, sort_keys=True).encode()).hexdigest()
        local_root = Path(caller_dir)
        resume_kwargs: dict[str, Any] = {
            "task_id": bound_task_id(),
            "caller": caller,
            "executor_id": remote_executor_id(CFG.execution) or "local",
            "input_fingerprint": fingerprint,
            "write": False,
        }
        if not (local_root / "job_scope.json").is_file():
            def _remote_json(name: str) -> dict | None:
                loaded = _executor().read_file(f"{caller_dir}/{name}", max_bytes=None)
                if not loaded.ok or not loaded.stdout.strip().startswith("{"):
                    return None
                try:
                    body = json.loads(loaded.stdout)
                except json.JSONDecodeError:
                    return None
                return body if isinstance(body, dict) else None

            declared_bed = f"{caller_dir}/footprints.bed"
            if formal:
                registered = _formal_registered_bed() or {}
                bed_ready = bool(registered.get("ok"))
                if bed_ready:
                    declared_bed = str(registered.get("path") or declared_bed)
            else:
                bed_ready = _executor().run(
                    f"test -s {shlex.quote(declared_bed)}",
                    effect=False,
                ).ok
            resume_kwargs.update({
                "footprint_bed": declared_bed,
                "scope": _remote_json("job_scope.json"),
                "identity": _remote_json("execution_identity.json"),
                "caller_bed_ready": bed_ready,
            })
        decision = plan_annotation_resume(local_root, **resume_kwargs)
        # The request must name the same task the original run recorded.
        # plan_annotation_resume compares that file; a missing identity rejects.
        if not decision.get("ok"):
            return {**res, "ok": False, "preview": True, "submitted": False,
                    "executed": False, "error": decision.get("reason"), "resume": decision}
        kept = set(slice_from_annotation([label for label, _d, _s in stage_specs]))
        stage_specs = [row for row in stage_specs if row[0] in kept]
        if not stage_specs or stage_specs[0][0] != "annotation":
            return {**res, "ok": False, "preview": True, "submitted": False, "executed": False,
                    "error": "annotation resume did not start at annotation"}
        stage_specs[0][2].files[f"{caller_dir}/{RESUME_NAME}"] = json.dumps(decision, indent=2) + "\n"
        res["resume"] = decision
        res["caller_rerun"] = False

    workflow = _sequential_workflow(name, [(label, spec) for label, _dir, spec in stage_specs])
    res["stages"] = [
        {"stage": label, "run_dir": run_dir, "spec": spec.as_dict(),
         "warnings": spec.warnings}
        for label, run_dir, spec in stage_specs
    ]
    res["workflow"] = workflow.as_dict()
    res["run_dir"] = caller_dir
    res["note"] = ("One composite job runs stages sequentially and stops at the first "
                   "failure. Poll its job_id with job_health(run_dir=run_dir).")
    from .genome_refs import resolve_genome_build
    from .independent_caller import submission_block

    _resolved_build, fasta, sizes = resolve_genome_build(CFG, build)
    ready_params = {key: value for key, value in (extra or {}).items() if isinstance(value, str)}
    ready_params.update({
        "bam": ds.bam or "",
        "peaks": ds.peaks or "",
        "genome": build,
        "genome_fasta": fasta,
        "chrom_sizes": sizes,
    })
    assessment = _assess_caller_execution(
        caller, caller_info, caller_spec,
        genome_confirmed=True,
        params=ready_params,
    )
    res["backend"] = "independent"
    res["independent"] = assessment
    res["plan_ready"] = assessment["plan_ready"]
    res["execution_ready"] = assessment["execution_ready"]
    res["execution_completed"] = False
    res["missing"] = assessment["missing"]
    res["missing_inputs"] = assessment["missing_inputs"]
    from .chromosome_gate import check_local_inputs, execution_block

    bench_ref = bool(
        (fasta and Path(str(fasta)).is_file())
        or (sizes and Path(str(sizes)).is_file())
        or (fasta and Path(str(fasta) + ".fai").is_file())
    )
    chrom_inputs = {
        "genome": build,
        "genome_confirmation": "confirmed",
        "bam": ds.bam,
        "peaks": ds.peaks,
        "fasta": fasta,
        "chrom_sizes": sizes,
        "caller": caller,
        "caller_profile": caller_info.get("chromosome_profile") if isinstance(caller_info, dict) else None,
        "require_reference": bench_ref,
    }
    chrom_report = check_local_inputs(**chrom_inputs)
    res["chromosome_compatibility"] = chrom_report
    if isinstance(res.get("workflow"), dict) and chrom_report:
        res["workflow"]["chromosome_compatibility"] = chrom_report
        res["workflow"]["chromosome_inputs"] = chrom_inputs
    blocked_chrom = execution_block(chrom_report)
    if blocked_chrom:
        return {
            **res, **blocked_chrom, "preview": True, "submitted": False, "executed": False,
        }
    if not assessment["plan_ready"]:
        return {
            **res, "ok": False, "preview": True, "submitted": False,
            "executed": False, "error": assessment["error"],
        }

    if not submit:
        res["preview"] = True
        res["submitted"] = False
        res["executed"] = False
        return res
    blocked = submission_block(assessment)
    if blocked:
        return {**res, **blocked, "preview": True}

    ex = _executor()
    for label, run_dir, spec in stage_specs:
        made = ex.mkdirs(run_dir)
        if not made.ok:
            return {**res, "ok": False,
                    "error": f"could not create {run_dir}: {made.stderr}"}
        merged, stage_scope = finalize_spec_payload(
            spec.as_dict(),
            source=f"benchmark_stage_{label}",
            job_stage=label,
        )
        if label == "caller":
            caller_written = ex.write_file(
                f"{caller_dir}/caller.spec.json", json.dumps(merged, indent=2),
            )
            if not caller_written.ok:
                return {**res, "ok": False, "error": caller_written.stderr or caller_written.stdout}
        else:
            scope_written = persist_job_scope(ex, run_dir, stage_scope)
            if not scope_written.ok:
                return {**res, "ok": False, "error": scope_written.stderr or scope_written.stdout}
            stage_written = ex.write_file(f"{run_dir}/spec.json", json.dumps(merged, indent=2))
            if not stage_written.ok:
                return {**res, "ok": False, "error": stage_written.stderr or stage_written.stdout}
        for path, content in spec.files.items():
            ex.mkdirs(str(Path(path).parent))
            ex.write_file(path, content)
    wf_labels = [label for label, _dir, _spec in stage_specs]
    workflow_body = workflow.as_dict()
    workflow_body["chromosome_compatibility"] = chrom_report
    workflow_body["chromosome_inputs"] = chrom_inputs
    root_written = _write_run_spec(
        ex,
        caller_dir,
        workflow_body,
        source="benchmark_workflow",
        job_stage="benchmark",
        workflow_stage_labels=wf_labels,
    )
    if not root_written.ok:
        return {**res, "ok": False, "error": root_written.stderr or root_written.stdout}

    submitted = submit_job(run_dir=caller_dir, ensure_image=ensure_image)
    if not submitted.get("ok"):
        return {**res, "ok": False, "submission": submitted,
                "error": submitted.get("error", "benchmark submission failed")}
    res["job_id"] = submitted["job_id"]
    res["scheduler"] = submitted.get("scheduler")
    res["submission"] = submitted
    res["submitted"] = True
    res["execution_completed"] = False
    return res


@mcp.tool()
@managed_science_tool("caller")
def benchmark_caller(caller: str, dataset: str, out_name: str | None = None,
                     fetch: bool = False, run_evaluate: bool = True,
                     run_gwas: bool = False,
                     sumstats: str | None = None, gwas_n: int | None = None,
                     trait_id: str | None = None, pip_bed: str | None = None,
                     footprint_dir: str | None = None,
                     submit: bool = False, extra: dict[str, str] | None = None,
                     ensure_image: bool = True,
                     confirm_workdir: bool = False,
                     skip_workdir_check: bool = False,
                     use_pipeline: bool | None = None,
                     downsample_pct: int | None = None,
                     seed: int | None = None,
                     pipeline_phase: str | None = None,
                     pipeline_mode: str = "run",
                     hint_tool: str | None = None,
                     pipeline_args: list[str] | None = None,
                     genome: str | None = None,
                     resume_from: str | None = None) -> dict[str, Any]:
    """Run one caller on a published **main**-profile benchmark dataset.

    Same reads / peaks / ChIP GT / footprint AUPRC code as the published comparison.
    Peak MPBS is a separate stage. When its metrics.json is missing, call
    ``run_downstream(stage='mpbs_peak')`` with peaks, FIMO, ChIP, the TF list,
    and the footprint BED. Before enabling evaluate, ask
    ``prompt_evaluate_metric_choice`` (footprint AUPRC vs MPBS vs both).
    Prefer ``benchmark_scbenchmark`` / ``benchmark_naked`` for those profiles.

    Builds one composite job:
      caller → motif(/import) → [evaluate] → [finemap → ldsc → optional gchromvar]

    Args:
        caller: method name, e.g. "TRAIL", "RGT-HINT", "Wellington". HINT is accepted as RGT-HINT.
        dataset: a name from list_benchmark_datasets(profile="main").
        out_name: run directory; defaults to "<caller>_<dataset>".
        fetch: download the dataset first if it is not local.
        run_evaluate: queue motif + ChIP evaluate when chip_bed is available.
        run_gwas: also queue finemap → ldsc → optional gchromvar (needs sumstats).
        sumstats: GWAS summary statistics (required when run_gwas=True).
        gwas_n: GWAS sample size (required for finemapping unless pip_bed is set).
        trait_id: trait label for LDSC / g-chromVAR outputs.
        pip_bed: existing SuSiE PIP BED; skips finemapping when set.
        footprint_dir: multi-CT footprint directory enabling g-chromVAR.
        submit: submit the composite job (True) or preview it (False).
        extra: extra template values passed through to prepare_run / GWAS stages.
        ensure_image: pull container images on the submit host first.
        use_pipeline: None = config default (independent registry drivers); True = explicit pipeline runner.
        downsample_pct: pipeline unit slice (default 100).
        seed: pipeline downsample seed (default 0).
        pipeline_phase: pipeline ``run --phase`` (all|caller|evaluate|post|…).
        pipeline_mode: runner subcommand (``run``, ``ensure``, ``plan``, ``build-gt-cache``, …).
            ``build-gt-cache`` prebuilds FIMO∩ChIP evaluate GT (per-TF bound + merged global)
            for the cell line in ``pipeline_args`` (e.g. ``['--cell-line', 'K562']``); requires
            ``use_pipeline=True`` and a synced live ``pipeline_repo``.
        hint_tool: naked profile only (hint_bc | hint_dnase | hint_atac).
        genome: assembly for MACS ``-g``, FIMO, and evaluate references.
        resume_from: ``annotation`` continues an existing run after the caller stage.
            The original task, executor, and input fingerprint must still match.
            A new submission leaves this unset and starts at the caller stage.
    """
    build, rejected = _validated_genome(genome, extra)
    if rejected:
        return rejected
    extra = _extra_with_genome(extra, build)
    ds = _resolve_dataset(dataset, fetch=fetch)
    if not ds.ok:
        return {"ok": False, "error": "dataset not ready", **ds.as_dict(),
                "hint": "call fetch_benchmark_data(dataset) or set benchmark_data_dir"}
    prof = getattr(ds, "profile", "main")
    if is_scbenchmark_profile(prof):
        return {"ok": False, "error": f"{dataset} is scbenchmark; "
                "use benchmark_scbenchmark(...)", "dataset": ds.as_dict()}
    if is_naked_profile(prof):
        return {"ok": False, "error": f"{dataset} is naked DNA; "
                "use benchmark_naked(...)", "dataset": ds.as_dict()}
    return _benchmark_on_resolved(
        caller=caller, ds=ds, dataset=dataset, out_name=out_name,
        run_evaluate=run_evaluate, run_gwas=run_gwas, sumstats=sumstats,
        gwas_n=gwas_n, trait_id=trait_id, pip_bed=pip_bed,
        footprint_dir=footprint_dir, submit=submit, extra=extra,
        ensure_image=ensure_image,
        confirm_workdir=confirm_workdir, skip_workdir_check=skip_workdir_check,
        use_pipeline=use_pipeline, downsample_pct=downsample_pct, seed=seed,
        pipeline_phase=pipeline_phase, pipeline_mode=pipeline_mode,
        hint_tool=hint_tool, pipeline_args=pipeline_args,
        resume_from=resume_from,
    )


@mcp.tool()
@managed_science_tool("caller")
def benchmark_naked(caller: str, dataset: str, out_name: str | None = None,
                    run_evaluate: bool = True,
                    submit: bool = False, extra: dict[str, str] | None = None,
                    ensure_image: bool = True,
                    confirm_workdir: bool = False,
                    skip_workdir_check: bool = False,
                    use_pipeline: bool | None = None,
                    downsample_pct: int | None = None,
                    seed: int | None = None,
                    pipeline_phase: str | None = None,
                    pipeline_mode: str = "run",
                    hint_tool: str | None = None,
                    pipeline_args: list[str] | None = None,
                    genome: str | None = None) -> dict[str, Any]:
    """Run a caller on a **naked-DNA** negative-control sample.

    Pipeline track: caller → motif → evaluate (K562 ChIP). No downsampling, no GWAS.
    Datasets: naked_SRR1565781_DNase, naked_SRR1565782_DNase, naked_SRR072187_ATAC
    (see list_benchmark_datasets(profile="naked")).

    Args:
        caller: registry name.
        dataset: naked_* name from list_benchmark_datasets(profile="naked").
        out_name: run directory; defaults to "<caller>_<dataset>".
        run_evaluate: ChIP AUPRC against K562 GT (default True).
        submit: submit now or preview.
        extra: extra template values for the caller.
        ensure_image: pull container images first.
        genome: assembly for MACS ``-g``, FIMO, and evaluate references.
    """
    build, rejected = _validated_genome(genome, extra)
    if rejected:
        return rejected
    extra = _extra_with_genome(extra, build)
    ds = _resolve_dataset(dataset, fetch=False)
    if not ds.ok:
        return {"ok": False, "error": "dataset not ready", **ds.as_dict(),
                "hint": "align naked FASTQ (config bam.url) and MACS2 peaks, or site local: paths"}
    if not is_naked_profile(ds.profile):
        return {"ok": False, "error": f"{dataset} is profile={ds.profile}, "
                "not naked; use benchmark_caller or benchmark_scbenchmark",
                "dataset": ds.as_dict()}
    return _benchmark_on_resolved(
        caller=caller, ds=ds, dataset=dataset, out_name=out_name,
        run_evaluate=run_evaluate, run_gwas=False, sumstats=None,
        gwas_n=None, trait_id=None, pip_bed=None, footprint_dir=None,
        submit=submit, extra=extra, ensure_image=ensure_image,
        require_motif_for_profile=True,
        confirm_workdir=confirm_workdir, skip_workdir_check=skip_workdir_check,
        use_pipeline=use_pipeline, downsample_pct=downsample_pct, seed=seed,
        pipeline_phase=pipeline_phase, pipeline_mode=pipeline_mode,
        hint_tool=hint_tool, pipeline_args=pipeline_args,
        profile="naked",
    )


@mcp.tool()
@managed_science_tool("caller")
def benchmark_scbenchmark(
    caller: str, sample: str | None = None, out_name: str | None = None,
    dataset: str | None = None,
    run_evaluate: bool = False, run_gwas: bool = False,
    sumstats: str | None = None, gwas_n: int | None = None,
    trait_id: str | None = None, pip_bed: str | None = None,
    footprint_dir: str | None = None,
    submit: bool = False, extra: dict[str, str] | None = None,
    ensure_image: bool = True,
    confirm_workdir: bool = False,
    skip_workdir_check: bool = False,
    use_pipeline: bool | None = None,
    downsample_pct: int | None = None,
    seed: int | None = None,
    pipeline_phase: str | None = None,
    pipeline_mode: str = "run",
    hint_tool: str | None = None,
    pipeline_args: list[str] | None = None,
    genome: str | None = None,
) -> dict[str, Any]:
    """Run a caller on **scbenchmark** BMMC pe_bulk cell type(s).

    ``sample`` (alias: ``dataset``) may be:
      * one CT: ``BM_CD34_Rep1_HSC_pe_bulk``
      * one replicate: ``BM_CD34_Rep1`` (fans out to all CTs in that replicate)
      * ``all`` (every configured replicate × CT)

    Default DAG per CT: caller → motif (no ChIP evaluate). Set ``run_gwas=True``
    with ``sumstats`` / ``gwas_n`` to append finemap → ldsc (g-chromVAR only when
    ``footprint_dir`` has ≥2 CT BEDs — typically after all CTs finish; use
    ``run_gwas`` / ``run_gchromvar`` for the multi-CT step).

    Args:
        caller: registry name.
        sample: pe_bulk name, replicate id, or "all".
        dataset: alias for ``sample`` (same vocabulary as list_benchmark_datasets /
            benchmark_caller) — use either, not both with conflicting values.
        out_name: base run name; per-CT runs append the sample stem when fanning out.
        run_evaluate: usually False (no ChIP on scbenchmark).
        run_gwas: append GWAS stages (needs sumstats).
        sumstats / gwas_n / trait_id / pip_bed / footprint_dir: GWAS inputs.
        submit: submit jobs or preview.
        extra: caller template extras.
        ensure_image: pull images first.
    """
    if sample and dataset and sample != dataset:
        return {"ok": False,
                "error": f"sample={sample!r} and dataset={dataset!r} disagree; "
                         "pass only one"}
    key = sample or dataset
    if not key:
        return {"ok": False, "error": "pass sample=… (or dataset=…) — pe_bulk name, "
                "replicate id, or 'all'"}
    build, rejected = _validated_genome(genome, extra)
    if rejected:
        return rejected
    extra = _extra_with_genome(extra, build)
    samples = expand_scbenchmark_samples(CFG, key)
    if not samples:
        reps = ", ".join(scbenchmark_replicates(CFG))
        return {"ok": False, "error": f"unknown scbenchmark sample '{key}'",
                "hint": f"pass a pe_bulk name, a replicate ({reps}), or 'all'"}

    # One batched existence probe for all fan-out CTs.
    exists_map = _exec_exists_map(collect_probe_paths(CFG, profile="scbenchmark"))
    jobs: list[dict[str, Any]] = []
    for ds_name in samples:
        ds = resolve_dataset(CFG, ds_name, fetch=False, exists=exists_map)
        if not ds.ok:
            jobs.append({"ok": False, "dataset": ds_name, "error": "dataset not ready",
                         **ds.as_dict()})
            continue
        ct_out = out_name
        if len(samples) > 1:
            base = out_name or f"{caller}_scb"
            ct_out = f"{base}_{ds_name}".replace("/", "_")
        one = _benchmark_on_resolved(
            caller=caller, ds=ds, dataset=ds_name, out_name=ct_out,
            run_evaluate=run_evaluate, run_gwas=run_gwas, sumstats=sumstats,
            gwas_n=gwas_n, trait_id=trait_id, pip_bed=pip_bed,
            footprint_dir=footprint_dir, submit=submit, extra=extra,
            ensure_image=ensure_image, require_motif_for_profile=True,
            confirm_workdir=confirm_workdir, skip_workdir_check=skip_workdir_check,
            use_pipeline=use_pipeline, downsample_pct=downsample_pct, seed=seed,
            pipeline_phase=pipeline_phase, pipeline_mode=pipeline_mode,
            hint_tool=hint_tool, pipeline_args=pipeline_args,
            profile="scbenchmark")
        jobs.append(one)

    ok_n = sum(1 for j in jobs if j.get("ok"))
    return {
        "ok": ok_n == len(jobs) and len(jobs) > 0,
        "profile": "scbenchmark",
        "caller": caller,
        "sample": key,
        "n_requested": len(samples),
        "n_ok": ok_n,
        "jobs": jobs,
        "note": (
            "Each cell type is one Slurm job (caller→motif[→GWAS]). "
            "For multi-CT g-chromVAR after all CTs complete, gather scored BEDs "
            "into a footprint_dir and call run_gchromvar / run_gwas."
            if len(samples) > 1 else
            "Single pe_bulk CT. Pass footprint_dir with ≥2 CT BEDs to enable g-chromVAR."
        ),
    }




@mcp.tool()
@auxiliary_tool("plot")
def plot_benchmark(run_dirs: list[str], out_name: str = "benchmark_figures",
                   top_tfs: int = 40, metrics: list[str] | None = None,
                   per_tf_metric: str = "auprc", panels: list[str] | None = None,
                   download_local: bool = False,
                   local_dir: str | None = None,
                   outdir: str | None = None) -> dict[str, Any]:
    """Plot evaluate results — one caller, or several compared side by side.

    Draws Per-TF footprint AUPRC, per-TF precision/recall with iso-F1 contours, a global
    comparison bar chart, and a callers x TFs AUPRC heatmap.

    Styling comes from the benchmark's own plot_theme.py, vendored unchanged, so
    figures match the manuscript's conventions: warm hues for motif-agnostic callers,
    cool for motif-informed, with the established name aliases.

    The default panels are the standard ones. To plot other numbers, choose a
    different per-TF metric with `per_tf_metric` (any key under `per_tf_metrics_by_tf`),
    name the global `metrics` for the comparison chart, and keep only the `panels` you
    want. For data that is not an evaluate run at all, use `plot_data`.

    Args:
        run_dirs: evaluate run directories (each containing metrics.json).
        out_name: run directory to write figures into.
        top_tfs: cap on TFs shown in the per-TF panels.
        metrics: metrics.json keys for the comparison bar chart (default: the
            standard auprc/precision/recall set that is present).
        per_tf_metric: per-TF metric for the AUPRC panel and heatmap (default auprc).
        panels: subset of per_tf, precision_recall, compare, heatmap (default all).
        download_local: also copy each figure to this machine.
        local_dir: destination for downloaded figures.
    """
    if not run_dirs:
        return {"ok": False, "error": "give at least one evaluate run_dir"}
    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {"ok": False, "error": "no biotools image under helper_images in the config"}
    if outdir:
        if not is_safe_path(outdir):
            return {"ok": False, "error": f"unsafe outdir: {outdir}"}
        outdir = outdir.rstrip("/")
    else:
        outdir = _run_dir(out_name)
    mount = CFG.execution.drivers_mount.rstrip("/")
    args = " ".join(f"--run-dir {shlex.quote(d)}" for d in run_dirs)
    for m in metrics or []:
        args += f" --metrics {shlex.quote(m)}"
    if per_tf_metric:
        args += f" --per-tf-metric {shlex.quote(per_tf_metric)}"
    if panels:
        args += f" --panels {shlex.quote(','.join(panels))}"
    cmd = container_exec(CFG, image,
                         f"python3 {mount}/_lib/viz/plot_evaluation.py {args} "
                         f"--outdir {shlex.quote(outdir)} --top-tfs {int(top_tfs)}",
                         gpu=False)
    ex = _executor()
    made = ex.mkdirs(outdir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout or "mkdirs failed",
                "outdir": outdir}
    res = ex.run(cmd, timeout=900)
    out: dict[str, Any] = {"ok": res.ok, "outdir": outdir, "log": (res.stderr or "")}
    if not res.ok:
        out["error"] = (res.stderr or res.stdout)
        return out
    got = ex.read_file(f"{outdir}/plots.json", max_bytes=None)
    figures: list[str] = []
    if got.ok and got.stdout.strip():
        try:
            parsed = json.loads(got.stdout)
            out["plots"] = parsed
            figures = [f for f in parsed.get("figures") or [] if f]
        except json.JSONDecodeError:
            pass
    if download_local and figures:
        dest = local_dir or str(Path.home() / ".cache" / "mcp-footprint" / "figures")
        local: list[str] = []
        for fig in figures:
            _res, lp = ex.fetch_file(fig, dest)
            if lp:
                local.append(lp)
        out["local_dir"] = dest
        out["local_figures"] = local
    return out


def _spec_paths(specs: str) -> list[str] | None:
    """Paths from ``Name=path`` specs. None when any path is unsafe."""
    paths: list[str] = []
    for item in str(specs or "").replace("\n", ",").split(","):
        piece = item.strip()
        if not piece:
            continue
        path = piece.split("=", 1)[1].strip() if "=" in piece else piece
        if not path or not is_safe_path(path):
            return None
        paths.append(path)
    return paths


def _file_nonempty(ex: Executor, path: str) -> bool:
    if not path or not is_safe_path(path):
        return False
    probed = ex.run(f"test -s {shlex.quote(path)}")
    return bool(probed.ok)


def run_set_figure(kind: str, specs: str, outdir: str, mode: str = "fraction") -> dict[str, Any]:
    """Draw UpSet or lineage composition inside biotools.

    This is not an MCP tool. ``settle_figures`` calls it through the same
    container wrapper as ``plot_data``. The host process does not import the
    plotting module.
    """
    if kind not in {"upset", "lineage"}:
        return {"ok": False, "error": f"unknown set figure: {kind}"}
    if mode not in {"fraction", "count", "both"}:
        return {"ok": False, "error": f"unknown composition mode: {mode}"}
    paths = _spec_paths(specs)
    if not paths:
        return {"ok": False, "error": "figure inputs are missing or unsafe"}
    if not outdir or not is_safe_path(outdir):
        return {"ok": False, "error": "output directory is missing or unsafe"}
    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {"ok": False, "error": "no biotools image under helper_images in the config"}
    ex = _executor()
    for path in paths:
        pre = ex.run(f"test -f {shlex.quote(path)}")
        if not pre.ok:
            return {"ok": False, "error": f"input file not found on the execution host: {path}",
                    "input": path}
    made = ex.mkdirs(outdir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout or "mkdirs failed",
                "outdir": outdir}
    from .runs import bind_dirs_for_paths
    extra = bind_dirs_for_paths(
        list(CFG.execution.binds or []),
        [*paths, outdir],
        container_paths=(CFG.execution.drivers_mount,),
    )
    mount = CFG.execution.drivers_mount.rstrip("/")
    command = (
        f"python3 {shlex.quote(mount + '/_lib/viz/set_figures.py')} "
        f"--kind {shlex.quote(kind)} --specs {shlex.quote(specs)} "
        f"--outdir {shlex.quote(outdir)} --mode {shlex.quote(mode)}"
    )
    cmd = container_exec(CFG, image, command, gpu=False, extra_binds=extra)
    res = ex.run(cmd, timeout=900)
    out: dict[str, Any] = {"ok": False, "outdir": outdir, "log": (res.stderr or "")}
    got = ex.read_file(f"{outdir}/plot.json", max_bytes=None)
    summary: dict[str, Any] = {}
    if got.ok and (got.stdout or "").strip():
        try:
            parsed = json.loads(got.stdout)
            if isinstance(parsed, dict):
                summary = parsed
        except json.JSONDecodeError:
            summary = {}
    if summary:
        out.update({k: v for k, v in summary.items() if k != "ok"})
    if not res.ok or not summary.get("ok"):
        out["error"] = summary.get("error") or (res.stderr or res.stdout or "") \
            or "set figure produced no output"
        out["figures"] = []
        out["figure"] = ""
        return out
    artifacts = [str(summary.get("figure") or "")]
    artifacts.extend(str(item) for item in summary.get("figures") or [] if item)
    if summary.get("table"):
        artifacts.append(str(summary["table"]))
    seen: list[str] = []
    for path in artifacts:
        if path and path not in seen:
            seen.append(path)
    missing = [path for path in seen if not _file_nonempty(ex, path)]
    if not seen or missing:
        out["ok"] = False
        out["figure"] = ""
        out["figures"] = []
        out["error"] = "container did not leave a readable figure: " + (missing[0] if missing else outdir)
        return out
    out["ok"] = True
    out["figure"] = str(summary.get("figure") or seen[0])
    out["figures"] = [str(item) for item in summary.get("figures") or [] if item]
    return out


@mcp.tool()
@auxiliary_tool("plot")
def plot_data(input: str, out_name: str = "figures", kind: str = "auto",
              x: str | None = None, y: list[str] | None = None,
              group: str | None = None, title: str | None = None,
              xlabel: str | None = None, ylabel: str | None = None,
              log_y: bool = False, sort: str | None = None, top: int | None = None,
              delimiter: str = "auto", transpose: bool = False,
              annotate: bool = False, figsize: str | None = None, dpi: int = 200,
              mask_diagonal: bool = False, vmax_percentile: float | None = None,
              gridsize: int = 30,
              download_local: bool = False,
              local_dir: str | None = None,
              outdir: str | None = None) -> dict[str, Any]:
    """Draw one simple figure from any numbers file on the execution host.

    The general-purpose companion to plot_benchmark: use it when the data is not an
    evaluate run — a pipeline `metrics.json`, an LDSC/g-chromVAR/GWAS result table, or
    an arbitrary TSV/CSV the user points at — and the request is just "plot this".
    A manuscript panel is drawn only when `list_figure_panels` names a driver for it.
    This tool does not accept a script written in the session.

    Reads a TSV/CSV table, or JSON (a list of records, a columnar object, or an object
    of numbers such as `metrics.json`), and draws one `bar`, `line`, `scatter`,
    `heatmap`, or `box` figure. Columns default to what is in the file: the first
    non-numeric column becomes the label axis and every numeric column a series;
    narrow it with `x` / `y`. Styling follows the benchmark's plot_theme.

    Figures are written under `{runs_root}/{out_name}/` on the execution host and the
    paths are returned. Set `download_local=True` to also copy each PNG back to this
    machine (into `local_dir`, default `~/.cache/mcp-footprint/figures`) and get
    `local_figures` for inline viewing.

    Driver code must be staged first — run `sync_drivers()` after editing drivers/.

    Args:
        input: table/JSON path on the execution host, visible to the container
            (under a configured bind, e.g. runs_root / the benchmark data dir).
        out_name: run directory under runs_root to write the figure into.
        kind: auto | bar | line | scatter | heatmap | box | hexbin (auto = line for a
            numeric x, else bar). hexbin uses the first two numeric columns.
        x: column for the x axis / row labels (default: first non-numeric column).
        y: numeric column(s) to plot; repeat or comma-separate (default: all numeric).
        group: categorical column splitting boxes when kind=box.
        title/xlabel/ylabel: figure labels.
        log_y: log-scale the value axis.
        sort: bar ordering — max|min|sum|mean|first|none (default max for bar).
        top: keep only the top N rows after sorting.
        delimiter: auto | tab | comma | space.
        transpose: heatmap only — flip rows and columns.
        annotate: print values on bars / heatmap cells.
        mask_diagonal: heatmap only; blank the diagonal of a square matrix.
        vmax_percentile: heatmap only; colour maximum is this percentile of the finite cells.
        gridsize: hexbin grid size.
        figsize: "W,H" in inches.
        dpi: raster resolution.
        download_local: also copy each figure to this machine.
        local_dir: destination for downloaded figures.
    """
    allowed = {"auto", "bar", "line", "scatter", "heatmap", "box", "hexbin"}
    if kind not in allowed:
        return {"ok": False, "error": f"unknown kind {kind!r}; use one of "
                                      f"{', '.join(sorted(allowed))}"}
    if not input:
        return {"ok": False, "error": "give an input table or JSON path"}
    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {"ok": False, "error": "no biotools image under helper_images in the config"}
    if not is_safe_path(out_name):
        return {"ok": False, "error": f"unsafe out_name: {out_name}"}
    if outdir:
        if not is_safe_path(outdir):
            return {"ok": False, "error": f"unsafe outdir: {outdir}"}
        outdir = outdir.rstrip("/")
    else:
        outdir = _run_dir(out_name)
    mount = CFG.execution.drivers_mount.rstrip("/")

    args = [f"--input {shlex.quote(input)}",
            f"--outdir {shlex.quote(outdir)}",
            f"--name {shlex.quote(out_name)}",
            f"--kind {shlex.quote(kind)}",
            f"--delimiter {shlex.quote(delimiter)}",
            f"--dpi {int(dpi)}"]
    if x:
        args.append(f"--x {shlex.quote(x)}")
    for item in y or []:
        args.append(f"--y {shlex.quote(str(item))}")
    if group:
        args.append(f"--group {shlex.quote(group)}")
    if title:
        args.append(f"--title {shlex.quote(title)}")
    if xlabel:
        args.append(f"--xlabel {shlex.quote(xlabel)}")
    if ylabel:
        args.append(f"--ylabel {shlex.quote(ylabel)}")
    if sort:
        args.append(f"--sort {shlex.quote(sort)}")
    if top is not None:
        args.append(f"--top {int(top)}")
    if figsize:
        args.append(f"--figsize {shlex.quote(figsize)}")
    if mask_diagonal:
        args.append("--mask-diagonal")
    if vmax_percentile is not None:
        args.append(f"--vmax-percentile {float(vmax_percentile)}")
    if kind == "hexbin":
        args.append(f"--gridsize {int(gridsize)}")
    for flag, on in (("--log-y", log_y), ("--transpose", transpose),
                     ("--annotate", annotate)):
        if on:
            args.append(flag)

    ex = _executor()
    pre = ex.run(f"test -f {shlex.quote(input)}")
    if not pre.ok:
        return {"ok": False, "error": f"input file not found on the execution host: {input}",
                "input": input}
    made = ex.mkdirs(outdir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout or "mkdirs failed",
                "outdir": outdir}
    cmd = container_exec(CFG, image,
                         f"python3 {mount}/_lib/viz/plot_generic.py " + " ".join(args),
                         gpu=False)
    res = ex.run(cmd, timeout=900)
    out: dict[str, Any] = {"ok": False, "outdir": outdir, "input": input,
                           "log": (res.stderr or "")}
    got = ex.read_file(f"{outdir}/plot.json", max_bytes=None)
    summary: dict[str, Any] = {}
    if got.ok and got.stdout.strip():
        try:
            summary = json.loads(got.stdout)
        except json.JSONDecodeError:
            summary = {}
    if summary:
        out.update({k: v for k, v in summary.items() if k not in {"ok", "input"}})
    if not res.ok or not summary.get("ok"):
        out["error"] = summary.get("error") or (res.stderr or res.stdout) \
            or "plot_generic produced no figure"
        return out
    out["ok"] = True
    figures = [f for f in summary.get("figures") or [] if f]
    if download_local and figures:
        dest = local_dir or str(Path.home() / ".cache" / "mcp-footprint" / "figures")
        local: list[str] = []
        for fig in figures:
            _res, lp = ex.fetch_file(fig, dest)
            if lp:
                local.append(lp)
        out["local_dir"] = dest
        out["local_figures"] = local
    return out


@mcp.tool()
def plan_figure_route(panel: str = "", figure_family: str = "",
                      n_panels: int = 1,
                      needs_custom_statistic: bool = False,
                      needs_shared_scale: bool = False,
                      needs_selection_rule: bool = False,
                      list_group: str | None = None) -> dict[str, Any]:
    """Choose a named drawing tool, or return one registered panel. Does not draw.

    Pass `panel` as a content id such as `cd34_caller_interval_jaccard`,
    `brain_celltype_jaccard_mds`, or `assay_footprint_length_ridges`.
    Older ids such as `4c` and `sf19` still resolve to that content id.
    A drawable panel names a script under
    `drivers/_lib/viz/` that runs in the biotools image on the execution host.
    A registered panel without a driver is not drawn, and no script is written
    on this machine. `figure_family` is only `simple_table`, `evaluate`,
    `length_ridge`, or `paper`, and only for a single simple figure.

    Pass ``list_group`` (``cd34``, ``brain``, ``supplementary``, or ``""`` for
    every panel) to return the driver catalog formerly exposed as
    ``list_figure_panels``. Explain the choice to the user in Chinese.
    """
    if list_group is not None:
        return _catalog_summary(list_group)
    return _plan_figure_route(
        panel=panel,
        figure_family=figure_family,
        n_panels=n_panels,
        needs_custom_statistic=needs_custom_statistic,
        needs_shared_scale=needs_shared_scale,
        needs_selection_rule=needs_selection_rule,
    )


def list_figure_panels(group: str = "") -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``plan_figure_route(list_group=...)``."""
    return _catalog_summary(group)


@mcp.tool()
def plan_figures(purpose: str = "", stage: str = "", goal: str = "",
                 stages_planned: list[str] | None = None,
                 requested: list[str] | None = None,
                 artifacts: dict[str, Any] | None = None) -> dict[str, Any]:
    """Decide which figures this run should draw. Does not draw.

    ``purpose`` is footprint, tf, comparison, lineage, benchmark, depth,
    resource, enrichment, qc, or user_request. An empty purpose uses ``goal``
    from ``plan_request`` (footprint_only, footprint_motif, footprint_evaluate,
    gwas_ldsc, gwas_gchromvar, gwas_full). ``stage`` is the workflow stage that
    has finished. ``artifacts`` names inputs that already exist; a missing
    optional input does not block the others. A path in ``existing_figures``
    is reused instead of drawn again. Explain the decisions in Chinese.
    """
    from .figure_plan import plan_figures as _plan_figures

    return _plan_figures(
        purpose=purpose,
        stage=stage,
        artifacts=artifacts,
        requested=requested,
        goal=goal,
        stages_planned=stages_planned,
    )


def _length_ridge_spec(spec: str) -> tuple[str, str]:
    text = str(spec).strip()
    if "=" not in text:
        return "", text
    label, path = text.rsplit("=", 1)
    return label.strip(), path.strip()


@mcp.tool()
@auxiliary_tool("plot")
def plot_length_ridges(layout: str = "grid",
                       hist: str | None = None,
                       hists: list[str] | None = None,
                       beds: list[str] | None = None,
                       methods: list[str] | None = None,
                       panels: list[str] | None = None,
                       class_tsv: str | None = None,
                       top_n: int = 10,
                       xmax: float | None = None,
                       sigma: float | None = None,
                       log_scale: str = "auto",
                       out_name: str = "length_ridges",
                       name: str = "length_ridges",
                       download_local: bool = False,
                       local_dir: str | None = None,
                       outdir: str | None = None) -> dict[str, Any]:
    """Draw footprint-length ridge plots in the SF17 / SF18 / SF19 style.

    ``layout="grid"`` is Supplementary Fig. 17 and 18: one column per condition
    (assay, cell type, region) and one ridge per method. Curves are
    max-normalized length histograms. A black tick marks the median. Pass a
    single name in ``methods`` to draw only that method — one ridge per column,
    or a single curve when there is one condition.

    ``layout="ranked"`` is Supplementary Fig. 19: one method, ridges ordered by
    footprint count. The baseline segment is the interquartile range and the
    tick is the median. Use it for cell types or regions of one caller. Two
    histogram files (``Cell type=path`` and ``Brain region=path``) become two
    panels. ``top_n`` keeps the largest groups in each panel (0 keeps all).

    The histogram TSV needs ``length_bp`` and ``n``. A grid table also has
    ``panel`` and ``method`` (as in ``assay_length_hist.tsv`` /
    ``cd34_length_hist.tsv``). A ranked table has ``name`` or ``cell_type``
    (as in ``summarize_run`` ``celltype_length_distribution.tsv``). The same
    cell-type table is a one-method grid when ``methods`` names that caller.
    BED specs are ``PANEL:RIDGE=path`` or ``RIDGE=path``; in a grid the ridge
    name is the method. Optional ``class_tsv`` (``cell_type``, ``class``,
    ``class_color``) colors ranked ridges.

    Figures land under ``{runs_root}/runs/units/{out_name}/``. Run
    ``sync_drivers()`` after editing ``drivers/``.

    Args:
        layout: ``grid`` (SF17/SF18) or ``ranked`` (SF19).
        hist: one histogram TSV on the execution host.
        hists: more tables as ``LABEL=path``. LABEL is the panel title when
            the file has no panel column.
        beds: footprint BEDs as ``PANEL:METHOD=path`` (grid) or ``NAME=path``
            (ranked). Length is ``end - start``.
        methods: callers to draw, in this order. One entry draws only that
            method. The everyday name is ``RGT-HINT``. ``HINT`` matches that method. Ranked layout accepts one.
        panels: column order for a grid, or which ranked panels to keep.
        class_tsv: ``cell_type`` / ``name``, ``class``, optional ``class_color``.
        top_n: ranked layout only; groups kept per panel (default 10, 0 = all).
        xmax: right edge of the length axis, in bp. Grid default follows the
            data (80 bp unless the 99th percentile reaches 120). Ranked default
            is 70 bp.
        sigma: Gaussian smooth in bp (grid 1, ranked 0.6).
        log_scale: ``auto`` (grid switches to log when some call set's 99th
            percentile is at least 120 bp), ``on``, or ``off``.
        out_name: run directory under runs_root.
        name: figure basename.
        download_local: also copy png/pdf/svg to this machine.
        local_dir: destination for that copy.
    """
    if layout not in {"grid", "ranked"}:
        return {"ok": False, "error": "layout must be grid or ranked"}
    if log_scale not in {"auto", "on", "off"}:
        return {"ok": False, "error": "log_scale must be auto, on, or off"}
    if top_n < 0:
        return {"ok": False, "error": "top_n must be >= 0"}
    if xmax is not None and xmax <= 0:
        return {"ok": False, "error": "xmax must be > 0"}
    if sigma is not None and sigma < 0:
        return {"ok": False, "error": "sigma must be >= 0"}
    method_list = [m.strip() for m in (methods or []) if m and str(m).strip()]
    if layout == "ranked" and len(method_list) > 1:
        return {"ok": False,
                "error": "ranked layout draws one method; pass a single methods entry or use layout=grid"}
    if not hist and not (hists or []) and not (beds or []):
        return {"ok": False, "error": "give a histogram TSV or at least one BED spec"}
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name or ""):
        return {"ok": False, "error": f"unsafe figure name: {name}"}
    if not is_safe_path(out_name):
        return {"ok": False, "error": f"unsafe out_name: {out_name}"}
    if outdir and not is_safe_path(outdir):
        return {"ok": False, "error": f"unsafe outdir: {outdir}"}

    inputs: list[tuple[str, str]] = []
    if hist:
        inputs.append(("hist", hist))
    for spec in list(hists or []) + list(beds or []):
        _label, path = _length_ridge_spec(spec)
        if not path:
            return {"ok": False, "error": f"spec needs a path: {spec}"}
        inputs.append((spec, path))
    if class_tsv:
        inputs.append(("class_tsv", class_tsv))
    for label, path in inputs:
        if not is_safe_path(path):
            return {"ok": False, "error": f"unsafe path in {label}: {path}"}

    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {"ok": False, "error": "no biotools image under helper_images in the config"}

    if outdir:
        outdir = outdir.rstrip("/")
    else:
        outdir = _run_dir(out_name)
    mount = CFG.execution.drivers_mount.rstrip("/")
    args = [
        f"--layout {shlex.quote(layout)}",
        f"--outdir {shlex.quote(outdir)}",
        f"--name {shlex.quote(name)}",
        f"--top-n {int(top_n)}",
        f"--log-scale {shlex.quote(log_scale)}",
    ]
    if hist:
        args.append(f"--hist {shlex.quote(hist)}")
    for spec in hists or []:
        args.append(f"--hist-spec {shlex.quote(spec)}")
    for spec in beds or []:
        args.append(f"--bed {shlex.quote(spec)}")
    for method in method_list:
        args.append(f"--method {shlex.quote(method)}")
    for panel in panels or []:
        if str(panel).strip():
            args.append(f"--panel {shlex.quote(str(panel).strip())}")
    if class_tsv:
        args.append(f"--class-tsv {shlex.quote(class_tsv)}")
    if xmax is not None:
        args.append(f"--xmax {float(xmax)}")
    if sigma is not None:
        args.append(f"--sigma {float(sigma)}")

    ex = _executor()
    for label, path in inputs:
        pre = ex.run(f"test -f {shlex.quote(path)}")
        if not pre.ok:
            return {"ok": False, "error": f"input file not found on the execution host: {path}",
                    "input": path, "spec": label}
    made = ex.mkdirs(outdir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout or "mkdirs failed",
                "outdir": outdir}
    cmd = container_exec(
        CFG, image,
        f"python3 {mount}/_lib/viz/plot_length_ridges.py " + " ".join(args),
        gpu=False,
    )
    res = ex.run(cmd, timeout=900)
    out: dict[str, Any] = {"ok": False, "outdir": outdir, "layout": layout,
                           "log": (res.stderr or "")}
    got = ex.read_file(f"{outdir}/plot.json", max_bytes=None)
    summary: dict[str, Any] = {}
    if got.ok and got.stdout.strip():
        try:
            parsed = json.loads(got.stdout)
            if isinstance(parsed, dict):
                summary = parsed
        except json.JSONDecodeError:
            summary = {}
    if summary:
        out.update({k: v for k, v in summary.items() if k != "ok"})
    if not res.ok or not summary.get("ok"):
        out["error"] = summary.get("error") or (res.stderr or res.stdout) \
            or "plot_length_ridges produced no figure"
        return out
    out["ok"] = True
    figures = [f for f in summary.get("figures") or [] if f]
    if download_local and figures:
        dest = local_dir or str(Path.home() / ".cache" / "mcp-footprint" / "figures")
        local: list[str] = []
        for fig in figures:
            _res, lp = ex.fetch_file(fig, dest)
            if lp:
                local.append(lp)
        out["local_dir"] = dest
        out["local_figures"] = local
    return out


@mcp.tool()
@auxiliary_tool("plot")
def plot_interval_jaccard(matrices: list[str],
                          classes: list[str] | None = None,
                          layers: str = "auto",
                          out_name: str = "interval_jaccard",
                          name: str = "interval_jaccard",
                          download_local: bool = False,
                          local_dir: str | None = None,
                          outdir: str | None = None) -> dict[str, Any]:
    """Draw interval-Jaccard squares from square TSVs on the execution host.

    This is the Supplementary Fig. 32 / 33 full-page square. It is not the
    small multi-panel grids of Supplementary Figs. 6, 11, and 30. Each ``LABEL=path``
    matrix is one subplot. Matrices in one call share a colour scale from 0
    to the 98th percentile of the off-diagonal values. The diagonal is left
    blank. Order is average linkage of 1 − Jaccard. A matching ``classes``
    entry (``LABEL=path``) supplies ``cell_type`` and ``class`` for the strip.
    ``layers=auto`` uses two name layers when a 5 pt label cannot fit every
    row, which is the 107-cell-type square.

    The script is ``drivers/_lib/viz/plot_interval_jaccard.py``, run in the
    biotools image. Paths are on the execution host.

    Args:
        matrices: square TSVs as ``LABEL=path``. The first row and column are names.
        classes: optional class tables as ``LABEL=path``, one per matrix label.
        layers: ``auto``, ``1``, or ``2``.
        out_name: run directory under runs_root.
        name: figure basename. Several matrices append the label.
        download_local: also copy png/pdf/svg to this machine.
        local_dir: destination for that copy.
        outdir: directory the plotter writes into. Default is ``{runs_root}/runs/units/{out_name}``.
    """
    if layers not in {"auto", "1", "2"}:
        return {"ok": False, "error": "layers must be auto, 1, or 2"}
    if not matrices:
        return {"ok": False, "error": "give at least one LABEL=path matrix"}
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name or ""):
        return {"ok": False, "error": f"unsafe figure name: {name}"}
    if not is_safe_path(out_name):
        return {"ok": False, "error": f"unsafe out_name: {out_name}"}
    specs: list[tuple[str, str]] = []
    for spec in list(matrices) + list(classes or []):
        label, path = _length_ridge_spec(spec)
        if not label or not path:
            return {"ok": False, "error": f"spec needs LABEL=path: {spec}"}
        if not is_safe_path(path):
            return {"ok": False, "error": f"unsafe path in {label}: {path}"}
        specs.append((label, path))
    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {"ok": False, "error": "no biotools image under helper_images in the config"}
    if outdir:
        if not is_safe_path(outdir):
            return {"ok": False, "error": f"unsafe outdir: {outdir}"}
        outdir = outdir.rstrip("/")
    else:
        outdir = _run_dir(out_name)
    mount = CFG.execution.drivers_mount.rstrip("/")
    args = [
        f"--outdir {shlex.quote(outdir)}",
        f"--name {shlex.quote(name)}",
        f"--layers {shlex.quote(layers)}",
    ]
    for spec in matrices:
        args.append(f"--matrix {shlex.quote(spec)}")
    for spec in classes or []:
        args.append(f"--class {shlex.quote(spec)}")
    ex = _executor()
    for label, path in specs:
        pre = ex.run(f"test -f {shlex.quote(path)}")
        if not pre.ok:
            return {"ok": False, "error": f"input file not found on the execution host: {path}",
                    "input": path, "spec": label}
    made = ex.mkdirs(outdir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout or "mkdirs failed",
                "outdir": outdir}
    cmd = container_exec(
        CFG, image,
        f"python3 {mount}/_lib/viz/plot_interval_jaccard.py " + " ".join(args),
        gpu=False,
    )
    res = ex.run(cmd, timeout=900)
    out: dict[str, Any] = {"ok": False, "outdir": outdir, "log": (res.stderr or "")}
    got = ex.read_file(f"{outdir}/plot.json", max_bytes=None)
    summary: dict[str, Any] = {}
    if got.ok and got.stdout.strip():
        try:
            parsed = json.loads(got.stdout)
            if isinstance(parsed, dict):
                summary = parsed
        except json.JSONDecodeError:
            summary = {}
    if summary:
        out.update({k: v for k, v in summary.items() if k != "ok"})
    if not res.ok or not summary.get("ok"):
        out["error"] = summary.get("error") or (res.stderr or res.stdout) \
            or "plot_interval_jaccard produced no figure"
        return out
    out["ok"] = True
    figures = [f for f in summary.get("figures") or [] if f]
    if download_local and figures:
        dest = local_dir or str(Path.home() / ".cache" / "mcp-footprint" / "figures")
        local: list[str] = []
        for fig in figures:
            _res, lp = ex.fetch_file(fig, dest)
            if lp:
                local.append(lp)
        out["local_dir"] = dest
        out["local_figures"] = local
    return out


def _require_analysis_root() -> str | None:
    root = (CFG.analysis_root or "").strip()
    return root or None


def _run_paper_figures(
    family: str,
    commands: list["_paper_figures.PaperFigureCommand"],
    errors: list[str],
    warnings: list[str] | None = None,
    *,
    download_local: bool = False,
    local_dir: str | None = None,
) -> dict[str, Any]:
    """Run planned paper-figure scripts in the biotools image and collect outputs."""
    if errors:
        return {"ok": False, "family": family, "error": "; ".join(errors)}
    if not commands:
        return {"ok": False, "family": family, "error": "nothing to draw"}
    root = _require_analysis_root()
    if root is None:
        return {"ok": False, "family": family,
                "error": _paper_figures.ANALYSIS_ROOT_HINT}
    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {"ok": False, "family": family,
                "error": "no biotools image under helper_images in the config"}

    ex = _executor()
    steps: list[dict[str, Any]] = []
    made_dirs: dict[str, bool] = {}
    for cmd in commands:
        script = _paper_figures.script_path(root, cmd.script)
        pre = ex.run(f"test -f {shlex.quote(script)}")
        if not pre.ok:
            steps.append({"label": cmd.label, "ok": False,
                          "error": f"figure script not found: {script}",
                          "hint": _paper_figures.ANALYSIS_ROOT_HINT})
            continue
        if cmd.out_dir not in made_dirs:
            made = ex.mkdirs(cmd.out_dir)
            made_dirs[cmd.out_dir] = made.ok
            if not made.ok:
                steps.append({"label": cmd.label, "ok": False, "out_dir": cmd.out_dir,
                              "error": made.stderr or made.stdout or "mkdirs failed"})
                continue
        run = ex.run(container_exec(
            CFG, image,
            _paper_figures.container_command(root, cmd.script, cmd.argv), gpu=False),
            timeout=3600)
        listing = ex.run(f"ls -1 {shlex.quote(cmd.out_dir)}")
        text = listing.stdout if listing.ok else ""
        found = _paper_figures.match_files(text, cmd.files)
        extra = _paper_figures.match_files(text, cmd.optional)
        step: dict[str, Any] = {
            "label": cmd.label,
            "ok": bool(run.ok and found),
            "out_dir": cmd.out_dir,
            "figures": [f"{cmd.out_dir}/{name}" for name in found + extra],
            "log": (run.stderr or run.stdout or ""),
        }
        if extra:
            step["optional_figures"] = [f"{cmd.out_dir}/{name}" for name in extra]
        missing = _paper_figures.missing_files(found, cmd.files)
        if missing:
            step["missing"] = missing
            if run.ok:
                step["error"] = ("the script finished but expected figure(s) were not "
                                 "written: " + ", ".join(missing))
        if not run.ok:
            step["error"] = (run.stderr or run.stdout or "script failed")
        steps.append(step)

    figures = [f for step in steps for f in step.get("figures") or []]
    out: dict[str, Any] = {
        "ok": bool(steps) and all(step.get("ok") for step in steps),
        "family": family,
        "analysis_root": root,
        "outdir": commands[0].out_dir if commands else None,
        "steps": steps,
        "figures": figures,
    }
    if warnings:
        out["warnings"] = list(warnings)
    if download_local and figures:
        dest = local_dir or str(Path.home() / ".cache" / "mcp-footprint" / "figures")
        local: list[str] = []
        for fig in figures:
            _res, lp = ex.fetch_file(fig, dest)
            if lp:
                local.append(lp)
        out["local_dir"] = dest
        out["local_figures"] = local
    return out


@mcp.tool()
@auxiliary_tool("plot")
def plot_method_overview(out_name: str = "method_overview",
                         variants: list[str] | None = None,
                         tsv: str | None = None, refresh_tsv: bool = False,
                         download_local: bool = False,
                         local_dir: str | None = None) -> dict[str, Any]:
    """Draw the method-overview figure: property table, visual cards, occupancy heatmaps.

    Runs `plot_property_table.py` and `plot_occupancy_heatmap.py` from
    `paths.analysis_root`, unchanged, inside the biotools image. Inputs are the
    `method_property_table.tsv` and the occupancy tables beside it; nothing is
    downloaded and no pipeline results are read.

    Args:
        out_name: run directory under runs_root to write into.
        variants: subset of `table`, `visual`, `agnostic_heatmap`, `informed_heatmap`
            (default all). `table`+`visual` come from one script run, the two
            heatmaps from another.
        tsv: method property table; defaults to the cohort table under analysis_root.
        refresh_tsv: allow the heatmap script to rewrite the pooled occupancy columns
            of that TSV in place (default off, so the analysis tree stays read-only).
        download_local: also copy the figures to this machine.
        local_dir: destination for downloaded figures.
    """
    outdir = _run_dir(out_name)
    commands, errors, warnings = _paper_figures.plan_method_overview(
        analysis_root=(CFG.analysis_root or ""), out_dir=outdir,
        variants=variants, tsv=tsv, refresh_tsv=refresh_tsv,
    )
    return _run_paper_figures("method_overview", commands, errors, warnings,
                              download_local=download_local, local_dir=local_dir)


@mcp.tool()
@auxiliary_tool("plot")
def plot_accuracy_robustness_scalability(assay: list[str] | None = None,
                                        out_name: str = "accuracy_robustness_scalability",
                        variants: list[str] | None = None,
                        runs_root: str | None = None,
                        replot_from_metrics: bool = True,
                        nostripe_only: bool = False, legend_only: bool = False,
                        include_tools: list[str] | None = None,
                        exclude_tools: list[str] | None = None,
                        cohort: str | None = None, pack: str | None = None,
                        download_local: bool = False,
                        local_dir: str | None = None) -> dict[str, Any]:
    """Rank callers on accuracy, robustness, scalability, and Integrated Score.

    Accuracy and robustness are ranked circles. Scalability is Core time and
    Peak memory. Integrated Score is the sum of Accuracy, Robustness and
    Scalability. Runs
    `dnase_figure2_square_heatmap/plot_rank_heatmap.py`
    from `paths.analysis_root` inside the biotools image. With
    `replot_from_metrics=True` (the default) it rebuilds from the
    `{assay}_accuracy_robustness_scalability_metrics.tsv` already in the
    output directory and needs no pipeline_runs. Figures are named
    `{assay}_accuracy_robustness_scalability_heatmap` and legends
    `accuracy_robustness_scalability_legend_*`.

    Args:
        assay: one or more of `dnase`, `atac`, `scatac`, `deaminase` (default dnase).
        out_name: run directory under runs_root; also where the metrics TSV is read
            from when replotting.
        variants: subset of `stripe` (labelled), `nostripe`, `notext`, `notext_all`,
            and `ai` (the unstriped 80 mm Illustrator panel). Default all — note the
            script writes every variant; this only selects which are reported.
        runs_root: pipeline results root; required when replot_from_metrics is false.
        replot_from_metrics: rebuild from the metrics TSV instead of pipeline_runs.
        nostripe_only: only write the `_nostripe` figure variants.
        legend_only: write the standalone legends and skip the heatmap.
        include_tools / exclude_tools: restrict the method rows.
        cohort / pack: cohort selection, as the script defines it.
        download_local: also copy the figures to this machine.
        local_dir: destination for downloaded figures.
    """
    outdir = _run_dir(out_name)
    commands, errors, warnings = _paper_figures.plan_accuracy_robustness_scalability(
        analysis_root=(CFG.analysis_root or ""), out_dir=outdir,
        assays=assay, variants=variants, runs_root=runs_root,
        replot_from_metrics=replot_from_metrics, nostripe_only=nostripe_only,
        legend_only=legend_only, include_tools=include_tools,
        exclude_tools=exclude_tools, cohort=cohort, pack=pack,
    )
    return _run_paper_figures("accuracy_robustness_scalability", commands, errors, warnings,
                              download_local=download_local, local_dir=local_dir)


@mcp.tool()
@auxiliary_tool("plot")
def plot_gwas_enrichment(kinds: list[str] | None = None,
                         out_name: str = "gwas_enrichment",
                         ldsc_dir: str | None = None,
                         gchromvar_dir: str | None = None,
                         expectations_tsv: str | None = None,
                         replicates: list[str] | None = None,
                         sig_p: float | None = None,
                         data_dir: str | None = None,
                         runs_root: str | None = None,
                         include_tools: list[str] | None = None,
                         cohort: str | None = None,
                         download_local: bool = False,
                         local_dir: str | None = None) -> dict[str, Any]:
    """Draw the LDSC / g-chromVAR GWAS-enrichment figures.

    Runs the paper's enrichment scripts from `paths.analysis_root` inside the biotools
    image. `ldsc`, `gchromvar`, and `pvalue` are the three panels of one run of
    `plot_enrichment_heatmap.py`, so that script runs once; the other kinds
    are separate scripts.

    Args:
        kinds: subset of `ldsc`, `gchromvar`, `pvalue`, `scbenchmark`, `multimethod`,
            `boxplot` (default ldsc + gchromvar).
        out_name: run directory under runs_root to write into.
        ldsc_dir: directory of `<replicate>_enrichment.tsv` LDSC results; required for
            ldsc/gchromvar/pvalue.
        gchromvar_dir: directory of g-chromVAR results; required for gchromvar.
        expectations_tsv: cell-type/trait expectation table for primary marking.
        replicates: replicate ids to draw; omitted means the script discovers them.
        sig_p: LDSC enrichment p-value threshold for the −log10(P) inner border.
        data_dir: pre-staged input root for kind multimethod.
        runs_root: pipeline results root; required for scbenchmark and boxplot.
        include_tools / cohort: restrict the methods, where the script supports it.
        download_local: also copy the figures to this machine.
        local_dir: destination for downloaded figures.
    """
    outdir = _run_dir(out_name)
    commands, errors, warnings = _paper_figures.plan_gwas_enrichment(
        analysis_root=(CFG.analysis_root or ""), out_dir=outdir, kinds=kinds,
        ldsc_dir=ldsc_dir, gchromvar_dir=gchromvar_dir,
        expectations_tsv=expectations_tsv, replicates=replicates, sig_p=sig_p,
        data_dir=data_dir, runs_root=runs_root, include_tools=include_tools,
        cohort=cohort,
    )
    return _run_paper_figures("gwas_enrichment", commands, errors, warnings,
                              download_local=download_local, local_dir=local_dir)


@mcp.tool()
def summarize_run(run_dir: str,
                  bed: str | None = None,
                  motif_dir: str | None = None,
                  annotations: str | None = None,
                  celltype_dirs: list[str] | None = None,
                  footprint_dir: str | None = None,
                  enrichment: str | None = None,
                  session_record: str | None = None,
                  bam: str | None = None,
                  caller: str | None = None,
                  top_tfs: int = 10,
                  top_celltypes: int = 3,
                  celltype_rank_n: int = 10,
                  profile_flank: int = 250,
                  chrom_sizes: str | None = None,
                  calling_threshold: float | None = None,
                  method_beds: list[str] | None = None,
                  evaluate_jsons: list[str] | None = None,
                  signal: str = "auto",
                  assay: str | None = None,
                  motif_signal_tsv: str | None = None,
                  motif_signal_stats: str | None = None,
                  motif_db: str | None = None,
                  cell_class_tsv: str | None = None,
                  footprint_annotated_motif_tsv: str | None = None,
                  motif_with_footprint_tsv: str | None = None,
                  motif_footprint_contrast_tsv: str | None = None,
                  motif_footprint_contrast_stats: str | None = None,
                  outdir: str | None = None,
                  download_local: bool = False,
                  local_dir: str | None = None) -> dict[str, Any]:
    """Write a readable summary after a footprint run finishes.

    Figures and the tables behind them are written first, then inserted into
    ``SUMMARY.md`` and ``summary.html``. Everything lands under
    ``{run_dir}/results_summary/`` (or ``outdir``) on the execution host:

    * ``tables/`` — TSV for every panel, including ranks the figure truncates
    * ``figures/`` — PNG and PDF
    * ``SUMMARY.md`` / ``summary.html`` — short conclusions, the confirmation
      tables (Table A and Table B), and the figures

    Conditional panels:

    * TF count rank and score rank — only when a motif annotation TSV exists.
      The figure shows ``top_tfs`` (default 10); the TSV keeps every TF.
    * Cell-type footprint counts — only with at least two cell-type BEDs
      (``footprint_dir`` or ``celltype_dirs``). The figure shows the
      ``celltype_rank_n`` cell types with the most footprints and the same
      number with the fewest (default 10). Shorter lists are drawn in full.
      When ``slugs.tsv`` (or per-library ``stats.tsv``) records ``n_cells``,
      each bar is labeled with that nucleus count after the footprint count,
      a second figure ranks the same cell types by nucleus count, and a
      scatter plots nucleus count against footprint count (one point per
      cell type, colored by cell class when ``cell_class_tsv`` — or a single
      discovered class table — is available). A name-prefix coloring is used
      for this scatter only when no class table is found.
    * Cell-type length violins — the ``celltype_rank_n`` cell types with the
      longest median footprint and the same number with the shortest. Mean
      length breaks median ties. One length chart per cell type is also
      written under ``figures/celltype_length/``.
    * Phenotype-linked cell types — only with a g-chromVAR table (``cell_type``
      and ``z``). The figure shows ``top_celltypes`` (default 3).
    * Position-score histogram with this run's calling threshold drawn on it.
      The threshold is ``calling_threshold`` when given, else a recorded cutoff,
      else the minimum score RGT-HINT or the caller retained. With at least two
      cell-type BEDs, each cell type also gets ``figures/position_score/<name>.png``.
      That line is the cutoff recorded beside that cell type's BED, otherwise
      the edge of the scores that cell type retained. A run-level
      ``calling_threshold`` does not replace those per-cell cutoffs.
    * Chromosome counts, and footprint count divided by chromosome length when
      ``chrom_sizes`` (or a ``chrom.sizes`` file beside the run) is available.
      With at least two cell-type BEDs, ``figures/chromosome_counts.png`` is the
      total across cell types, and each cell type also gets
      ``figures/chromosome_counts/<name>.png`` with its own count and density.
    * Annotation composition: footprints with no TF, exactly one TF, and two
      or more — only after motif annotation. With at least two cell-type
      annotation tables, ``figures/annotation_composition.png`` is the total
      across those cell types, and each cell type also gets
      ``figures/annotation_composition/<name>.png``.
    * One point per TF, footprint count against mean strength. The top
      ``top_tfs`` names are labeled (default 10).
    * Coverage profile of the strongest footprint, with the called interval
      shaded. The event depends on the assay: ATAC/scATAC counts Tn5
      insertions, DNase counts DNase cut sites (5' ends, no Tn5 shift), and
      deaminase counts C→T/G→A conversion sites (a pseudo-cutsite BAM counts
      the synthetic 5' ends already placed on those sites). Assay comes from
      ``assay``, else ``spec.json`` / ``library.json``, else confirmation Q2.
      This panel is part of a finished calling summary.
    * Mean signal of every footprint, centered, immediately after that profile,
      using the same event (Tn5 insertions, DNase cuts, or deaminase conversions).
    * Motif-centered strand signal with a JASPAR sequence logo on the same
      x-axis, under the motif, only when both ``motif_signal_tsv`` and
      ``motif_db`` are given. The logo uses the matrix whose name matches the
      motif and whose width is closest to the plotted median motif width.
    * The same plotter redraws ``footprint_annotated_motif_strand_mean`` and
      ``motif_with_footprint_strand_mean`` (and ``tables/by_celltype/<cell>/``)
      when those profile TSVs already exist or are passed in.
    * Motif-centered merged Tn5 with vs without footprint overlap
      (``motif_footprint_contrast*.tsv``), after motif TF annotation and when the
      contrast profile table exists or is passed in. ``motif_db`` defaults to the
      agent reference bundle (same MEME file as the motif stage).
    * Footprint Jaccard: the MDS scatter is always drawn. The clustered heatmap
      is drawn only when there are at most 20 cell types.
    * Footprint Jaccard colored by cell class, after a ``cell_type`` + ``class``
      table (TSV, CSV, or xlsx). CATLAS Table S4 is read from its ``Cell type``
      and ``Cell class`` columns; ids are matched with hyphens, underscores,
      and slashes removed, so ``ITL23_3`` matches ``IT-L2/3-3``. Prefer a
      prepared ``cell_type`` / ``class`` TSV whose ``cell_type`` values are the
      run's own names, passed as ``cell_class_tsv``. The run also looks for
      ``cell_class.tsv`` (and the other shipped names) beside the run, its
      parent, the footprint directory, and ``results_summary/tables``. One
      table is used and named in the summary. None or several become
      ``questions``. Do not invent classes from cell-type name prefixes.
    * Basic comparison across methods when ``method_beds`` lists more than the
      run itself (``NAME=path``).
    * Evaluate comparison when ``evaluate/metrics.json`` or
      ``mpbs_peak/metrics.json`` exists, or ``evaluate_jsons`` is passed.

    A sibling ``{run}_motif`` annotation table and ``{run}_gchromvar/gchromvar.tsv``
    are picked up automatically. The confirmation table comes from
    ``session_record``, else ``{run_dir}/mcp_session_record.json``. Omitted panels
    are listed in ``manifest.json`` under
    ``skipped``. Run ``sync_drivers()`` after editing ``drivers/``.

    Args:
        run_dir: finished caller directory (``footprints.bed``).
        bed: footprint BED, if it is not ``{run_dir}/footprints.bed``.
        motif_dir: motif-stage directory containing ``footprint_tf_annotations.tsv``.
        annotations: annotation TSV path, if it is not beside the motif dir.
        celltype_dirs: one directory per cell type, or directories of per-type BEDs.
        footprint_dir: directory of per-cell-type BEDs (the g-chromVAR input).
        enrichment: ``gchromvar.tsv`` or a directory that contains it.
        session_record: session record JSON with ``table_a`` / ``table_b``.
        bam: alignment used for the top-footprint profile.
        caller: caller name, used for score direction (Wellington is lower-is-stronger).
        top_tfs: TF ranks drawn in the figures (default 10).
        top_celltypes: phenotype-associated cell types drawn (default 3).
        celltype_rank_n: how many cell types to take from each end (default 10).
            Count bars use the footprint-count ranking. The length violin uses
            the median-length ranking. The nucleus-count bars, when ``n_cells``
            is available, use that ranking.
        profile_flank: bases of signal shown on each side of the footprint.
        chrom_sizes: two-column chromosome length table for the count/length panel.
        calling_threshold: vertical line on the position-score histogram.
        method_beds: extra caller BEDs as ``NAME=path``, for the basic comparison.
        evaluate_jsons: evaluate metric JSON files as ``NAME=path``.
        signal: ``auto``, ``atac-cuts`` (Tn5 5' ends), ``dnase-cuts`` (DNase 5'
            cut sites), ``deaminase-edits`` (C→T / G→A conversions), or ``depth``.
        assay: ``ATAC-seq`` | ``scATAC`` | ``DNase-seq`` | ``deaminase`` |
            ``pseudo-cutsite``. Used when ``signal`` is ``auto``. Also read from
            the run's ``spec.json`` / ``library.json`` and from confirmation Q2.
        motif_signal_tsv: precomputed motif-centered strand profile
            (motif, offset_bp, n_sites, mean_merged, mean_plus_read, mean_minus_read).
        motif_signal_stats: optional per-motif n and median width for matrix choice.
        motif_db: JASPAR MEME file for sequence logos on motif-centered panels.
            Optional: defaults to the configured ``motif_db_meme`` reference (the
            same file the motif annotation stage uses).
        cell_class_tsv: ``cell_type`` and ``class`` table for the colored Jaccard
            scatter and the cells-versus-footprints scatter. TSV, CSV, or an
            xlsx with ``Cell type`` and ``Cell class`` (CATLAS Table S4). An
            optional ``class_color`` or ``Cell class color`` column supplies
            the point colors. When omitted, the summary searches the usual
            filenames and, if it cannot choose one, returns ``questions``.
        footprint_annotated_motif_tsv: strand profile of footprints annotated as
            the motif. Also picked up from ``results_summary/tables`` when present.
        motif_with_footprint_tsv: strand profile of motif hits that overlap a
            footprint. Same discovery as the annotated-footprint profile.
        motif_footprint_contrast_tsv: merged motif-centered profile comparing
            FIMO hits with vs without any footprint overlap (``group`` column).
        motif_footprint_contrast_stats: optional stats table for that contrast.
        outdir: where to write the summary (default ``{run_dir}/results_summary``).
        download_local: also copy the summary, PNGs, and TSVs to this machine.
        local_dir: destination for that copy.
    """
    paths = {
        "run_dir": run_dir,
        "bed": bed,
        "motif_dir": motif_dir,
        "annotations": annotations,
        "footprint_dir": footprint_dir,
        "enrichment": enrichment,
        "session_record": session_record,
        "bam": bam,
        "caller": caller,
        "chrom_sizes": chrom_sizes,
        "motif_signal_tsv": motif_signal_tsv,
        "motif_signal_stats": motif_signal_stats,
        "motif_db": motif_db,
        "cell_class_tsv": cell_class_tsv,
        "footprint_annotated_motif_tsv": footprint_annotated_motif_tsv,
        "motif_with_footprint_tsv": motif_with_footprint_tsv,
        "motif_footprint_contrast_tsv": motif_footprint_contrast_tsv,
        "motif_footprint_contrast_stats": motif_footprint_contrast_stats,
        "outdir": outdir,
    }
    for label, path in paths.items():
        if path and not is_safe_path(str(path)):
            return {"ok": False, "error": f"unsafe {label}: {path}"}
    for path in celltype_dirs or []:
        if not path or not is_safe_path(path):
            return {"ok": False, "error": f"unsafe celltype_dirs entry: {path}"}
    for spec in list(method_beds or []) + list(evaluate_jsons or []):
        _label, _, raw = spec.partition("=")
        raw = raw.strip()
        if not raw or not is_safe_path(raw):
            return {"ok": False, "error": f"unsafe comparison path: {spec}"}
    if top_tfs < 1 or top_celltypes < 1 or celltype_rank_n < 1:
        return {"ok": False, "error": "top_tfs, top_celltypes, and celltype_rank_n must be >= 1"}
    if profile_flank < 0:
        return {"ok": False, "error": "profile_flank must be >= 0"}

    if not motif_db:
        motif_db = CFG.motif_db_meme or CFG.motif_db or None
    if motif_db and not is_safe_path(str(motif_db)):
        return {"ok": False, "error": f"unsafe motif_db: {motif_db}"}

    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {"ok": False, "error": "no biotools image under helper_images in the config"}

    ex = _executor()
    pre = ex.run(f"test -d {shlex.quote(run_dir)}")
    if not pre.ok:
        return _run_dir_missing_payload(run_dir)
    if not bed and not footprint_dir and not (celltype_dirs or []):
        gated = _formal_registered_bed()
        if gated is not None:
            if not gated.get("ok"):
                return gated
            bed = str(gated["path"])
        elif not ex.run(
            f"test -f {shlex.quote(run_dir.rstrip('/') + '/footprints.bed')} || "
            f"test -f {shlex.quote(run_dir.rstrip('/') + '/footprints_scored.bed')}"
        ).ok:
            return {"ok": False,
                    "error": f"no footprints.bed in {run_dir}",
                    "run_dir": run_dir,
                    "probed_execution": _executor_probe_identity()}

    dest_dir = (outdir or f"{run_dir.rstrip('/')}/results_summary").rstrip("/")
    if not is_safe_path(dest_dir):
        return {"ok": False, "error": f"unsafe outdir: {dest_dir}"}
    made = ex.mkdirs(dest_dir)
    if not made.ok:
        return {"ok": False, "error": made.stderr or made.stdout or "mkdirs failed",
                "outdir": dest_dir}

    confirmation = (session_record or "").strip()
    if not confirmation:
        recorded = f"{run_dir.rstrip('/')}/mcp_session_record.json"
        if ex.run(f"test -f {shlex.quote(recorded)}").ok:
            confirmation = recorded
        else:
            snap = {
                "Q_table": [],
                "note": "no session record; Q table was not copied",
            }
            confirmation = f"{dest_dir}/session_q.json"
            written = ex.write_file(
                confirmation, json.dumps(snap, ensure_ascii=False, indent=2),
            )
            if not written.ok:
                confirmation = ""

    mount = CFG.execution.drivers_mount.rstrip("/")
    args = [
        f"--run-dir {shlex.quote(run_dir)}",
        f"--outdir {shlex.quote(dest_dir)}",
        f"--top-tfs {int(top_tfs)}",
        f"--top-celltypes {int(top_celltypes)}",
        f"--celltype-rank-n {int(celltype_rank_n)}",
        f"--profile-flank {int(profile_flank)}",
    ]
    for flag, value in (
        ("--bed", bed),
        ("--motif-dir", motif_dir),
        ("--annotations", annotations),
        ("--footprint-dir", footprint_dir),
        ("--enrichment", enrichment),
        ("--bam", bam),
        ("--caller", caller),
        ("--chrom-sizes", chrom_sizes),
        ("--confirmation-json", confirmation or None),
        ("--motif-signal-tsv", motif_signal_tsv),
        ("--motif-signal-stats", motif_signal_stats),
        ("--motif-db", motif_db),
        ("--cell-class-tsv", cell_class_tsv),
        ("--footprint-annotated-motif-tsv", footprint_annotated_motif_tsv),
        ("--motif-with-footprint-tsv", motif_with_footprint_tsv),
        ("--motif-footprint-contrast-tsv", motif_footprint_contrast_tsv),
        ("--motif-footprint-contrast-stats", motif_footprint_contrast_stats),
    ):
        if value:
            args.append(f"{flag} {shlex.quote(str(value))}")
    if calling_threshold is not None:
        args.append(f"--calling-threshold {float(calling_threshold)}")
    if signal and signal != "auto":
        args.append(f"--signal {shlex.quote(signal)}")
    if assay and str(assay).strip():
        args.append(f"--assay {shlex.quote(str(assay).strip())}")
    for path in celltype_dirs or []:
        args.append(f"--celltype-dir {shlex.quote(path)}")
    for spec in method_beds or []:
        args.append(f"--method-bed {shlex.quote(spec)}")
    for spec in evaluate_jsons or []:
        args.append(f"--evaluate-json {shlex.quote(spec)}")

    cmd = container_exec(
        CFG, image,
        f"python3 {mount}/_lib/viz/run_summary.py " + " ".join(args),
        gpu=False,
    )
    res = ex.run(cmd, timeout=7200)
    manifest_path = f"{dest_dir}/manifest.json"
    out: dict[str, Any] = {
        "ok": False,
        "run_dir": run_dir,
        "outdir": dest_dir,
        "summary": f"{dest_dir}/SUMMARY.md",
        "html": f"{dest_dir}/summary.html",
        "manifest": manifest_path,
        "log": (res.stderr or res.stdout or ""),
    }
    got = ex.read_file(manifest_path, max_bytes=None)
    manifest: dict[str, Any] = {}
    if got.ok and got.stdout.strip():
        try:
            parsed = json.loads(got.stdout)
            if isinstance(parsed, dict):
                manifest = parsed
        except json.JSONDecodeError:
            manifest = {}
    if manifest:
        out["conclusions"] = manifest.get("conclusions") or []
        out["figures"] = manifest.get("figures") or []
        out["tables"] = manifest.get("tables") or []
        out["skipped"] = manifest.get("skipped") or []
        out["questions"] = manifest.get("questions") or []
        out["panels"] = manifest.get("panels") or {}
        if manifest.get("errors"):
            out["errors"] = manifest["errors"]
    if not res.ok or not manifest.get("ok"):
        out["error"] = (
            (manifest.get("errors") or [None])[0]
            or (res.stderr or res.stdout or "summarize_run produced no manifest")        )
        return out
    local_bed = bed if bed and Path(str(bed)).is_file() else None
    if local_bed is None:
        for candidate in (
            Path(run_dir) / "footprints.bed",
            Path(run_dir) / "footprints_scored.bed",
        ):
            if candidate.is_file():
                local_bed = str(candidate)
                break
    if local_bed:
        from .chromosome_gate import check_local_inputs, load_stored_report, supplement_report

        stored = load_stored_report(run_dir)
        chrom_report, chrom_blocked = supplement_report(stored, check_local_inputs(
            footprint_bed=str(local_bed),
            chrom_sizes=chrom_sizes,
            genome_confirmation="missing",
            require_reference=bool(chrom_sizes and Path(str(chrom_sizes)).is_file()),
        ))
        if chrom_report:
            out["chromosome_compatibility"] = chrom_report
            if chrom_blocked:
                reasons = (chrom_report.get("result_check") or {}).get("block_reasons") or chrom_report.get("block_reasons") or []
                out["ok"] = False
                out["needs_confirmation"] = True
                out["error"] = "chromosome names or lengths do not match: " + "; ".join(str(item) for item in reasons)
                out["ask"] = (
                    "The chromosome names, reference lengths, or coordinates do not match. "
                    "Confirm this report and change the inputs. The result is not accepted until they agree."
                )
                return out
    elif bed and not Path(str(bed)).is_file():
        from .chromosome_gate import unchecked_report

        out["chromosome_compatibility"] = unchecked_report(
            unread=["footprints"],
            note="The requested footprint BED is not readable on this host. This result is not PASS.",
        )
    out["ok"] = True
    if download_local:
        dest = local_dir or str(
            Path.home() / ".cache" / "mcp-footprint" / "results_summary" / Path(run_dir).name
        )
        wanted = [out["summary"], out["html"]]
        wanted += [p for p in (manifest.get("figures") or []) if str(p).endswith(".png")]
        wanted += list(manifest.get("tables") or [])
        local: list[str] = []
        for fig in wanted:
            _res, lp = ex.fetch_file(fig, dest)
            if lp:
                local.append(lp)
        out["local_dir"] = dest
        out["local_files"] = local
    if out.get("ok"):
        try:
            from .context_manager import bound_task_id, default_manager
            from .execution_result import index_run_artifacts

            bound = bound_task_id()
            if bound:
                task = default_manager().task_get(bound)
                run_id = None
                if task.get("ok"):
                    run_id = (task.get("task") or {}).get("last_run_id")
                if run_id:
                    indexed = index_run_artifacts(
                        task_id=bound,
                        run_id=str(run_id),
                        paths={
                            "summary": out["summary"],
                            "html": out["html"],
                            "manifest": out["manifest"],
                        },
                        require_success=True,
                    )
                    if indexed.get("ok"):
                        out["results_index"] = indexed
                    else:
                        out["results_index_error"] = indexed
        except Exception:
            pass
    return out


@mcp.tool()
@auxiliary_tool("report")
def publish_notebook_report(
    task_id: str | None = None,
    run_id: str | None = None,
    session_dir: str | None = None,
    output_dir: str | None = None,
) -> dict[str, Any]:
    """Generate a Jupyter notebook report from a recorded task/run.

    This publishes a notebook from an execution record that already exists.
    It does not plan figures (``plan_figures``) and it is not a preparation
    step. Call it when the user asks for the notebook and a ``task_id`` or
    ``session_dir`` is known. Uses the same execution-record evidence as
    ``RUN_REPORT.html``. Does not
    invent caller results. A notebook write failure returns ``ok: false`` and
    is not indexed as a successful report. Pass an explicit ``task_id`` (and
    usually ``run_id``) or a finished autopilot ``session_dir`` that already
    holds ``execution_record.json``.
    """
    from .context_manager import bound_task_id, default_manager, require_task_id
    from .execution_record import publish_execution_report
    from .execution_result import index_run_artifacts
    from .notebook_report import generate_notebook_report

    record: dict[str, Any] | None = None
    safe_task = None
    safe_run = None
    if session_dir:
        if not is_safe_path(session_dir):
            return {"ok": False, "error": f"unsafe session_dir: {session_dir}"}
        candidate = Path(session_dir) / "execution_record.json"
        if not candidate.is_file():
            return {"ok": False, "error": "execution_record_missing", "session_dir": session_dir}
        try:
            loaded = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": "execution_record_corrupt", "detail": str(exc)}
        if not isinstance(loaded, dict):
            return {"ok": False, "error": "execution_record_invalid"}
        record = loaded
        safe_task = str(record.get("task_id") or task_id or "").strip() or None
        safe_run = str(record.get("run_id") or run_id or "").strip() or None
    else:
        chosen_task = str(task_id or bound_task_id() or "").strip()
        if not chosen_task:
            return {"ok": False, "error": "task_required", "detail": "Pass task_id or session_dir"}
        try:
            safe_task = require_task_id(chosen_task)
        except Exception as exc:
            return {"ok": False, "error": "task_invalid", "detail": str(exc)}
        manager = default_manager()
        task_path = manager.store.directory / "tasks" / safe_task / "task.json"
        if not task_path.is_file():
            return {"ok": False, "error": "task_not_found", "task_id": safe_task}
        task = manager.store.read_json(task_path)
        safe_run = str(run_id or task.get("last_run_id") or "").strip()
        if not safe_run:
            return {"ok": False, "error": "run_required", "task_id": safe_task}
        exec_path = (
            manager.store.directory / "tasks" / safe_task / "runs" / safe_run
            / "execution" / "execution.json"
        )
        run_path = manager.store.directory / "tasks" / safe_task / "runs" / safe_run / "run.json"
        if not run_path.is_file():
            return {"ok": False, "error": "run_not_found", "task_id": safe_task, "run_id": safe_run}
        run_body = manager.store.read_json(run_path)
        status = str(run_body.get("execution_status") or "")
        if status in {"failed", "timeout", "cancelled", "dry_run", "running"}:
            return {
                "ok": False,
                "error": "execution_not_successful",
                "detail": status,
                "task_id": safe_task,
                "run_id": safe_run,
            }
        if exec_path.is_file():
            try:
                loaded = json.loads(exec_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    record = loaded
            except (OSError, json.JSONDecodeError) as exc:
                return {"ok": False, "error": "execution_record_corrupt", "detail": str(exc)}
        if record is None:
            config = task.get("scientific_configuration") or {}
            record = {
                "schema_version": 2,
                "execution_id": run_body.get("execution_id") or f"{safe_run}:report",
                "task_id": safe_task,
                "run_id": safe_run,
                "status": status or "complete",
                "frozen_config": config if isinstance(config, dict) else {},
                "config_version": task.get("current_config_version"),
                "started_at": run_body.get("started_at"),
                "finished_at": run_body.get("completed_at"),
                "units": [],
                "phases": [],
                "errors": [],
            }
    if not isinstance(record, dict):
        return {"ok": False, "error": "execution_record_invalid"}
    if str(record.get("status") or "") in {"failed", "timeout", "cancelled", "dry_run"}:
        return {
            "ok": False,
            "error": "execution_not_successful",
            "detail": record.get("status"),
            "task_id": safe_task,
            "run_id": safe_run,
        }
    dest = output_dir or session_dir
    if not dest and safe_task and safe_run:
        dest = str(
            default_manager().store.directory / "tasks" / safe_task / "runs" / safe_run / "report"
        )
    if not dest:
        return {"ok": False, "error": "output_dir_required"}
    if not is_safe_path(str(dest)):
        return {"ok": False, "error": f"unsafe output_dir: {dest}"}
    Path(dest).mkdir(parents=True, exist_ok=True)
    published = publish_execution_report(record, dest)
    notebook = published.get("notebook_report") if isinstance(published, dict) else None
    if not isinstance(notebook, dict):
        notebook = generate_notebook_report(record, dest)
    if not published.get("ok") or not notebook.get("ok"):
        return {
            "ok": False,
            "error": (notebook or {}).get("error") or published.get("error") or "notebook_failed",
            "task_id": safe_task,
            "run_id": safe_run,
            "notebook_report": notebook,
            "report_paths": published.get("report_paths"),
        }
    paths = dict(published.get("report_paths") or {})
    if notebook.get("path"):
        paths["notebook"] = str(notebook["path"])
    indexed = None
    if safe_task and safe_run:
        indexed = index_run_artifacts(
            task_id=safe_task,
            run_id=safe_run,
            paths=paths,
            execution_id=record.get("execution_id"),
            require_success=True,
        )
        if not indexed.get("ok"):
            return {
                "ok": False,
                "error": indexed.get("error") or "index_failed",
                "detail": indexed.get("detail"),
                "task_id": safe_task,
                "run_id": safe_run,
                "notebook_report": notebook,
                "report_paths": paths,
            }
    return {
        "ok": True,
        "task_id": safe_task,
        "run_id": safe_run,
        "config_version": record.get("config_version"),
        "notebook_report": notebook,
        "report_paths": paths,
        "results_index": indexed,
    }


@mcp.tool()
def record_execution_result(
    task_id: str,
    run_id: str | None = None,
    execution_id: str | None = None,
    executor_id: str | None = None,
    job_id: str | None = None,
    status: str | None = None,
    diagnostic: str | None = None,
    dry_run: bool = False,
    mock: bool = False,
    client_request_id: str | None = None,
) -> dict[str, Any]:
    """Record a terminal execution result onto one task/run archive.

    A staged job already writes an execution record. Call this when the user
    asks to archive a terminal status for a known ``task_id`` that already has
    a run. Do not record success when this task has no execution evidence.
    Looking up which task exists is ``context_resolve``, not this tool. Maps success,
    failure, timeout, and cancel onto archived statuses. A
    dry-run preview is never stored as execution success. Pass ``mock=True``
    for offline tests without SSH or Slurm. Repeated ``client_request_id``
    values are idempotent.
    """
    from .execution_result import record_execution_result as _record

    return _record(
        task_id=task_id,
        run_id=run_id,
        execution_id=execution_id,
        executor_id=executor_id,
        job_id=job_id,
        status=status,
        dry_run=dry_run,
        diagnostic=diagnostic,
        client_request_id=client_request_id,
        mock=mock,
        runs_root=str(CFG.runs_root or "") or None,
    )


@mcp.tool()
def make_browser_tracks(run_dir: str, peaks: str | None = None, bam: str | None = None,
                        genome: str | None = None, coverage: bool = True) -> dict[str, Any]:
    """Build an IGV-ready track bundle for a finished run.

    Writes a 1 bp cut-site bigWig (the signal the calls were actually made from,
    taken from the assay-corrected BAM so it is not displaced by 4 bp), a read-depth
    bigWig, tabix-indexed footprint and peak BEDs, and an igv_session.xml that
    opens all of them at once with sensible colours.

    Paths inside the session are relative, so the tracks directory can be copied
    or downloaded and still open. IGV must already have the genome loaded — the
    session names it but does not ship it.

    Args:
        run_dir: a finished run directory containing footprints.bed.
        peaks: peak file to include as a track.
        bam: alignment to build signal from; defaults to what the run used.
        genome: IGV genome id. Required; the configured reference is not used when this is omitted.
        coverage: also build the read-depth track.
    """
    if not is_safe_path(run_dir):
        return {"ok": False, "error": f"unsafe run_dir: {run_dir}"}
    gated = _formal_registered_bed()
    if gated is not None:
        if not gated.get("ok"):
            return gated
        run_dir = str(Path(str(gated["path"])).parent)
    bio = CFG.helper_images.get("biotools") or {}
    image, _pull = resolve_image(CFG, bio)
    if not image:
        return {"ok": False, "error": "no biotools image under helper_images in the config"}
    ex = _executor()
    bed_probe = str(gated["path"]) if gated is not None else run_dir + "/footprints.bed"
    pre = ex.run(f"test -d {shlex.quote(run_dir)} && "
                 f"test -f {shlex.quote(bed_probe)}")
    if not pre.ok:
        return {"ok": False, "error": f"run_dir missing or no footprints.bed: {run_dir}",
                "run_dir": run_dir}
    mount = CFG.execution.drivers_mount.rstrip("/")
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    build = explicit_genome_build(genome)
    if not build:
        return {**genome_clarification_needed(), "run_dir": run_dir}
    args = [f"--outdir {shlex.quote(run_dir)}", f"--genome {shlex.quote(build)}"]
    if peaks:
        args.append(f"--peaks {shlex.quote(peaks)}")
    if bam:
        args.append(f"--bam {shlex.quote(bam)}")
    if not coverage:
        args.append("--no-coverage")
    cmd = container_exec(CFG, image,
                         f"bash {mount}/_lib/run_make_tracks.sh " + " ".join(args), gpu=False)
    res = ex.run(cmd, timeout=3600)
    tracks_json = f"{run_dir}/tracks/tracks.json"
    out: dict[str, Any] = {"ok": res.ok, "tracks_dir": f"{run_dir}/tracks",
                           "igv_session": f"{run_dir}/tracks/igv_session.xml",
                           "log": (res.stdout or "")}
    if not res.ok:
        out["error"] = (res.stderr or res.stdout)
        return out
    got = ex.read_file(tracks_json, max_bytes=None)
    if not (got.ok and got.stdout.strip()):
        out["ok"] = False
        out["error"] = f"missing or empty artifact: {tracks_json}"
        return out
    try:
        out["tracks"] = json.loads(got.stdout)
    except json.JSONDecodeError:
        out["ok"] = False
        out["error"] = f"unreadable tracks.json: {tracks_json}"
    return out


@mcp.tool()
@auxiliary_tool("setup")
def sync_drivers() -> dict[str, Any]:
    """Publish the caller snapshot that jobs bind. Does not rewrite the shared drivers directory.

    The snapshot is ``{runs_root}/_caller_sources/<executor>/<caller>/versions/<id>``.
    ``paths.drivers_dir`` stays the configured path and is not deleted or replaced.
    """
    from .operation_auth import effect_refused
    from .source_sync import publish_caller_tree

    blocked_effect = effect_refused("sync_drivers")
    if blocked_effect:
        return blocked_effect
    blocked = _setup_gate("sync_drivers")
    if blocked:
        return blocked
    ex = _executor()
    published = publish_caller_tree(CFG, ex)
    return {
        "ok": bool(published.get("ok")),
        "local": str(CFG.drivers_local),
        "remote": str(published.get("drivers_dir") or ""),
        "shared_drivers_dir": CFG.drivers_dir,
        "shared_directory_changed": False,
        "mount": CFG.execution.drivers_mount,
        "version_id": published.get("version_id", ""),
        "deployed_digest": published.get("deployed_digest", ""),
        "sync_status": published.get("sync_status", ""),
        "pipeline_status": published.get("pipeline_status", ""),
        "pipeline_using": published.get("pipeline_using", ""),
        "detail": published.get("error") or published.get("sync_status", ""),
    }


@mcp.tool()
@auxiliary_tool("setup")
def ensure_pipeline_global_config(
    pipeline_repo: str | None = None,
    pipeline_runs_root: str | None = None,
) -> dict[str, Any]:
    """Copy ``config.global.toml`` and change only ``output_root``.

    The checkout is ``{work_dir}/methods/pipeline`` and the output directory is
    ``{work_dir}/runs/pipeline``. Pass an absolute ``pipeline_repo`` or
    ``pipeline_runs_root`` to use an external location. Other TOML keys are unchanged.
    """
    from .pipeline_benchmark_runner import ensure_pipeline_global_config as _ensure

    blocked = _setup_gate("ensure_pipeline_global_config")
    if blocked:
        return blocked
    return _ensure(
        CFG,
        _executor(),
        pipeline_repo=pipeline_repo,
        pipeline_runs_root=pipeline_runs_root,
    )


@mcp.tool()
@auxiliary_tool("setup")
def sync_bundled_pipeline() -> dict[str, Any]:
    """Publish the bundled pipeline inside the caller snapshot.

    A missing local tree is ``not_synced``. The command keeps ``paths.pipeline_repo``.
    This tool does not ``rsync --delete`` that shared directory.
    """
    from .pipeline_paths import bundled_tree_complete, resolve_pipeline_repo_local
    from .source_sync import publish_caller_tree

    blocked = _setup_gate("sync_bundled_pipeline")
    if blocked:
        return blocked
    local = resolve_pipeline_repo_local(CFG)
    configured = CFG.pipeline_repo
    if not bundled_tree_complete(local):
        return {
            "ok": False,
            "local": local,
            "remote": "",
            "pipeline_status": "not_synced",
            "pipeline_using": configured,
            "shared_directory_changed": False,
            "error": (
                "Bundled tree missing in MCP repo. Pipeline was not synced. "
                f"Jobs keep the configured path {configured}. Run "
                "scripts/sync_bundled_pipeline.py --apply from a checkout that "
                "has benchmark/pipeline alongside the agent."
            ),
        }
    ex = _executor()
    published = publish_caller_tree(CFG, ex, pipeline_source=local)
    synced = bool(published.get("ok")) and published.get("pipeline_status") == "synced"
    return {
        "ok": synced,
        "local": local,
        "remote": str(published.get("pipeline_dir") or ""),
        "pipeline_status": published.get("pipeline_status", "not_synced"),
        "pipeline_using": published.get("pipeline_using") or configured,
        "shared_directory_changed": False,
        "version_id": published.get("version_id", ""),
        "deployed_digest": published.get("deployed_digest", ""),
        "sync_status": published.get("sync_status", ""),
        "sync": published.get("error") or published.get("sync_status", ""),
        "error": published.get("error", ""),
    }


def _archive_warnings(rows: list[dict[str, Any]]) -> list[str]:
    """Collect ``checksum_warning`` / ``checksum_changed`` text from staged archive rows."""
    warnings: list[str] = []
    for row in rows:
        prefix = row.get("id") or row.get("name")
        for key in ("checksum_warning", "checksum_changed"):
            text = row.get(key)
            if text:
                warnings.append(f"{prefix}: {text}")
    return warnings


def _relay_reference_archive(
    ex: Any,
    url: str,
    remote_dest: str,
    failure_text: str,
    *,
    sha256: str = "",
    md5: str = "",
) -> dict[str, Any] | None:
    """Controller download for a reference URL the execution host could not fetch.

    The controller is probed inside ``resolve_blocked_download``. Returns the
    transfer record, an error when this machine also cannot fetch, or None when
    the command is already running on this machine.
    """
    from .download_route import (
        DownloadRouteError,
        classify_failure,
        resolve_blocked_download,
    )

    if str(getattr(getattr(ex, "cfg", None), "mode", "") or "") != "ssh":
        return None
    kind = classify_failure(None, failure_text, failure_text)
    try:
        return resolve_blocked_download(
            kind=kind, url=url, dest=remote_dest, host=ex,
            sha256=sha256, md5=md5,
        )
    except DownloadRouteError as exc:
        return {"error": str(exc), "kind": exc.kind}


@mcp.tool()
@auxiliary_tool("reference_fetch")
def ensure_references(names: list[str] | None = None, force: bool = False) -> dict[str, Any]:
    """Download configured reference files that are absent on the execution host.

    A real download uses the tool confirmation. The presence check
    below still runs only after that switch, because a missing file is fetched.

    Reference entries may be plain paths or managed mappings with ``filename``,
    ``url``, optional ``sha256``, and ``unpack`` (``none`` or ``gzip``). Downloads
    run on the local/SSH execution host, use a temporary file, verify SHA-256 when
    supplied, and are atomically moved into ``paths.reference_cache_dir``.

    Existence is probed in **one** SSH round-trip for all selected names. Omit
    ``names`` only when you intend to walk every managed asset — that can still
    be slow if many URLs need downloading (server-side timeout 7200s/asset), but
    the presence check itself no longer serialises dozens of SSH calls.

    Args:
        names: managed reference keys to check; omit for every configured asset.
        force: redownload even when the target already exists.
    """
    blocked = _setup_gate("ensure_references")
    if blocked:
        return blocked
    selected = names or sorted(CFG.reference_assets)
    unknown = sorted(set(selected) - set(CFG.reference_assets))
    if unknown:
        return {"ok": False, "error": f"unknown managed reference(s): {', '.join(unknown)}",
                "available": sorted(CFG.reference_assets)}
    ex = _executor()
    script = f"{CFG.drivers_dir.rstrip('/')}/_lib/reference_cache.py"
    paths = []
    for name in selected:
        path = (CFG.reference_assets[name] or {}).get("path", "")
        if path:
            paths.append(path)
    present = ex.paths_exist(paths, timeout=120)
    rows = []
    warnings: list[str] = []
    ok = True
    for name in selected:
        asset = CFG.reference_assets[name]
        path = asset.get("path", "")
        url = asset.get("url", "")
        filled_from = ""
        if not url:
            from .download_catalog import catalog_reference

            genome = str(((CFG.raw or {}).get("references") or {}).get("genome") or "")
            known = catalog_reference(name, genome)
            if known and str(known.get("url") or "").startswith("https://"):
                url = str(known["url"])
                asset = dict(asset)
                if not asset.get("sha256") and known.get("sha256"):
                    asset["sha256"] = known["sha256"]
                if not asset.get("md5") and known.get("md5"):
                    asset["md5"] = known["md5"]
                if not asset.get("unpack") and known.get("unpack"):
                    asset["unpack"] = known["unpack"]
                filled_from = "download.yaml"
        if not path or not is_safe_path(path):
            rows.append({"name": name, "status": "error", "error": "unsafe or empty path"})
            ok = False
            continue
        if present.get(path) and not force:
            rows.append({"name": name, "status": "present", "path": path})
            continue
        if not url:
            rows.append({"name": name, "status": "needs_source", "path": path,
                         "error": "set url or install a reference bundle"})
            ok = False
            continue
        if not url.startswith("https://"):
            rows.append({"name": name, "status": "error",
                         "error": "reference URLs must use https"})
            ok = False
            continue
        from .operation_auth import effect_refused

        blocked_effect = effect_refused("ensure_references")
        if blocked_effect:
            rows.append({
                "name": name, "status": "blocked", "path": path,
                "error": blocked_effect["error"], "executes": False,
            })
            ok = False
            continue
        from .step_eta import planned_download

        planned = planned_download("ensure_references") or {}
        if planned.get("blocked"):
            rows.append({
                "name": name,
                "status": "blocked",
                "path": path,
                "error": planned.get("note") or "this reference download in the plan does not work",
            })
            ok = False
            continue
        ckpt = _setup_checkpoint(CFG, f"ref_{name}")
        command = (f"python3 {shlex.quote(script)} fetch --url {shlex.quote(url)} "
                   f"--output {shlex.quote(path)} --unpack "
                   f"{shlex.quote(asset.get('unpack', 'none'))} "
                   f"--progress-file {shlex.quote(ckpt)}")
        if asset.get("sha256"):
            command += f" --sha256 {shlex.quote(asset['sha256'])}"
        if asset.get("md5"):
            command += f" --md5 {shlex.quote(asset['md5'])}"
        if force:
            command += " --force"
        relayed: dict[str, Any] | None = None
        if planned.get("route") == "controller":
            from .download_route import DownloadRouteError, resolve_blocked_download

            staging = path + ".download"
            try:
                relayed = resolve_blocked_download(
                    kind="connect",
                    url=url,
                    dest=staging,
                    host=ex,
                    sha256=str(asset.get("sha256") or ""),
                    md5=str(asset.get("md5") or ""),
                )
            except DownloadRouteError as exc:
                rows.append({"name": name, "path": path, "ok": False, "error": str(exc)})
                ok = False
                continue
            res = ex.run(command + f" --source-file {shlex.quote(staging)}", timeout=7200)
            if res.ok:
                ex.run(f"rm -f {shlex.quote(staging)}", timeout=60)
        else:
            res = ex.run(command, timeout=7200)
            from .download_route import classify_failure, relayable

            failure_kind = classify_failure(None, res.stdout or "", res.stderr or "")
            if not res.ok and relayable(failure_kind):
                staging = path + ".download"
                relayed = _relay_reference_archive(
                    ex, url, staging,
                    (res.stderr or "") + "\n" + (res.stdout or ""),
                    sha256=str(asset.get("sha256") or ""),
                    md5=str(asset.get("md5") or ""),
                )
                if relayed and relayed.get("route"):
                    res = ex.run(
                        command + f" --source-file {shlex.quote(staging)}",
                        timeout=7200,
                    )
                    if res.ok:
                        ex.run(f"rm -f {shlex.quote(staging)}", timeout=60)
        row: dict[str, Any] = {"name": name, "path": path, "ok": res.ok}
        if filled_from:
            row["filled_from"] = filled_from
            row["note"] = f"the config has no URL; used {url} from {filled_from}"
        if relayed and relayed.get("note"):
            row["note"] = " ".join(part for part in (row.get("note"), relayed["note"]) if part)
            row["route"] = relayed.get("route")
        if res.ok:
            try:
                row.update(json.loads(res.stdout.splitlines()[-1]))
            except (ValueError, IndexError):
                row["status"] = "downloaded"
            if row.get("checksum_warning"):
                warnings.append(f"{name}: {row['checksum_warning']}")
            if row.get("checksum_changed"):
                warnings.append(f"{name}: {row['checksum_changed']}")
        else:
            detail = (res.stderr or res.stdout)
            if relayed and relayed.get("error"):
                detail = f"{detail} {relayed['error']}".strip()
            row.update({"status": "error", "error": detail})
            ok = False
        rows.append(row)
    return {"ok": ok, "cache_dir": CFG.reference_cache_dir, "references": rows,
            "warnings": warnings}


@mcp.tool()
def install_reference_bundle(url: str | None = None, sha256: str | None = None,
                             md5: str | None = None,
                             force: bool = False,
                             cache_dir: str | None = None,
                             local_archive: str | None = None,
                             confirm_workdir: bool = False,
                             skip_workdir_check: bool = False) -> dict[str, Any]:
    """Install a public reference tar/zip bundle: verify, extract, record checksums.

    The archive is installed into ``paths.reference_cache_dir`` (or ``cache_dir``).
    Verification is enforced when a checksum is declared; when none is given the
    archive is hashed and a ``checksum_warning`` is returned.
    Installing the bundle uses the tool confirmation.

    ``local_archive`` points at a copy of the archive that is **already on the
    execution host** (e.g. left there by an earlier run). The network is skipped,
    that file's md5/sha256 are written beside it as ``.md5``/``.sha256`` sidecars
    and stored in the bundle marker, and an already-populated ``cache_dir`` is
    adopted as-is rather than re-extracted. Use this when the cluster already has
    the files and you only need the checksums recorded for comparison.
    """
    from .operation_auth import effect_refused

    blocked_effect = effect_refused("install_reference_bundle")
    if blocked_effect:
        return blocked_effect
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="install_reference_bundle",
    )
    if wd:
        return wd
    selected_url = url or CFG.reference_bundle.get("url", "")
    selected_sha = sha256 or CFG.reference_bundle.get("sha256", "")
    selected_md5 = md5 or CFG.reference_bundle.get("md5", "")
    archive = (local_archive or "").strip()
    if archive and (not archive.startswith("/") or not is_safe_path(archive)):
        return {"ok": False, "error": "local_archive must be a safe absolute path"}
    if not archive and not selected_url.startswith("https://"):
        return {"ok": False, "error": "a public https bundle URL is required "
                                      "(or pass local_archive for an on-host copy)"}
    if selected_sha and not re.fullmatch(r"[0-9a-fA-F]{64}", selected_sha):
        return {"ok": False, "error": "sha256 must contain exactly 64 hex characters"}
    if selected_md5 and not re.fullmatch(r"[0-9a-fA-F]{32}", selected_md5):
        return {"ok": False, "error": "md5 must contain exactly 32 hex characters"}
    cache = (cache_dir or "").strip() or CFG.reference_cache_dir
    if not cache or not cache.startswith("/") or not is_safe_path(cache):
        return {"ok": False, "error": "cache_dir must be a safe absolute path"}
    script = f"{CFG.drivers_dir.rstrip('/')}/_lib/reference_cache.py"
    command = (f"python3 {shlex.quote(script)} bundle --url {shlex.quote(selected_url)} "
               f"--cache-dir {shlex.quote(cache)}")
    if archive:
        command += f" --source-archive {shlex.quote(archive)}"
    if selected_sha:
        command += f" --sha256 {shlex.quote(selected_sha)}"
    if selected_md5:
        command += f" --md5 {shlex.quote(selected_md5)}"
    if force:
        command += " --force"
    ex = _executor()
    res = ex.run(command, timeout=7200)
    relayed: dict[str, Any] | None = None
    if not res.ok and not archive:
        bundle_name = Path(selected_url.split("?", 1)[0]).name or "bundle"
        staging = str(Path(cache).parent / f".relay-{bundle_name}")
        relayed = _relay_reference_archive(
            ex, selected_url, staging,
            (res.stderr or "") + "\n" + (res.stdout or ""),
            sha256=selected_sha, md5=selected_md5,
        )
        if relayed and relayed.get("route"):
            res = ex.run(command + f" --source-archive {shlex.quote(staging)}", timeout=7200)
            archive = staging
    out: dict[str, Any] = {"ok": res.ok, "cache_dir": cache, "url": selected_url}
    if relayed and relayed.get("note"):
        out["note"] = relayed["note"]
        out["route"] = relayed.get("route")
    if archive:
        out["local_archive"] = archive
    if res.ok:
        try:
            out.update(json.loads(res.stdout.splitlines()[-1]))
        except (ValueError, IndexError):
            out["log"] = res.stdout
    else:
        detail = (res.stderr or res.stdout)
        if relayed and relayed.get("error"):
            detail = f"{detail} {relayed['error']}".strip()
        out["error"] = detail
    return out


@mcp.tool()
def plan_evaluate_ground_truth(
    cell_line: str | None = None,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    fimo_root: str | None = None,
    cache_root: str | None = None,
    probe: bool = True,
) -> dict[str, Any]:
    """Plan evaluate GT (Reference Set or user paths) — call before evaluate, not during.

    Pass explicit ``chip_bed`` / ``tf_list`` / ``cache_root`` when the user supplies
    their own files (no Zenodo download offered). Omit them to use config defaults
    and staged Reference Set under ``benchmark_reference_set``.
    """
    exists: dict[str, bool] | None = None
    if probe:
        probe_paths = [
            chip_bed or "", tf_list or "", fimo_root or CFG.fimo_root or "",
            cache_root or "", CFG.reference_cache_dir,
        ]
        for _cell, path in (CFG.chip_bed_map or {}).items():
            probe_paths.append(path)
        exists = _exec_exists_map(probe_paths)
    exists_map = exists or {}

    def _exists(p: str) -> bool:
        return exists_map.get(p, False) if p else False

    return _plan_evaluate_ground_truth(
        CFG,
        cell_line=cell_line,
        chip_bed=chip_bed,
        tf_list=tf_list,
        fimo_root=fimo_root,
        cache_root=cache_root,
        chip_bed_user=bool(chip_bed),
        tf_list_user=bool(tf_list),
        cache_root_user=bool(cache_root),
        fimo_root_user=bool(fimo_root),
        exists=_exists,
    )


@mcp.tool()
def check_reference_paths(
    probe: bool = True,
    confirm_repair: bool = False,
) -> dict[str, Any]:
    """Probe reference paths on the execution host (FIMO tree, config vs disk).

    Reports ``fimo.effective`` when the cache is ready, warns when ``references.fimo_root``
    points at a missing legacy name, and lists optional ``repairs`` (symlinks).
    After the user OKs the audit, call again with ``confirm_repair=True`` to create
    those symlinks (former ``repair_reference_paths``).
    """
    from .reference_path_audit import (
        audit_reference_paths,
        paths_to_probe,
        shell_repair_commands,
    )

    if not probe and CFG.execution.mode == "ssh" and not confirm_repair:
        return {
            "ok": False,
            "probe": False,
            "error": (
                "mode is ssh, so reference paths are not on this machine. "
                "Pass probe=True to stat them on the SSH host. "
                "The local filesystem was not consulted."
            ),
        }
    if probe or confirm_repair:
        exists_map = _exec_exists_map(paths_to_probe(CFG))
        exists = lambda p: exists_map.get(p, False)
    else:
        exists = lambda p: Path(p).exists()
    audit = audit_reference_paths(CFG, exists=exists)
    if not confirm_repair:
        return {"ok": audit.get("ok"), "probe": probe, **audit}

    repairs = audit.get("repairs") or []
    cmds = shell_repair_commands(repairs)
    out: dict[str, Any] = {"ok": False, "audit": audit, "commands": cmds, "probe": probe}
    if not repairs:
        out["ok"] = audit.get("ok", False)
        out["note"] = "nothing to repair"
        return out
    ex = _executor()
    errors: list[str] = []
    for cmd in cmds:
        res = ex.run(cmd, timeout=120)
        if not res.ok:
            errors.append((res.stderr or res.stdout or cmd))
    out["ok"] = not errors and audit.get("ok", True)
    if errors:
        out["error"] = "; ".join(errors)
    else:
        out["note"] = "re-run check_reference_paths() to verify"
    return out


def repair_reference_paths(
    confirm_repair: bool = False,
    probe: bool = True,
) -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``check_reference_paths(confirm_repair=...)``."""
    if not confirm_repair:
        audit = check_reference_paths(probe=probe)
        repairs = (audit.get("repairs") if isinstance(audit, dict) else None) or []
        if not repairs:
            return {"ok": audit.get("ok", False), "audit": audit, "commands": [], "note": "nothing to repair"}
        return {
            "ok": False,
            "needs_confirmation": True,
            "audit": audit,
            "error": "repair not confirmed — call check_reference_paths(confirm_repair=True)",
        }
    return check_reference_paths(probe=probe, confirm_repair=True)


@mcp.tool()
def plan_fimo_cache_staging(
    fimo_root: str | None = None,
    probe: bool = True,
) -> dict[str, Any]:
    """Plan FIMO cache (Zenodo 23171620 download or ensure_fimo recompute)."""
    exists_map: dict[str, bool] = {}
    if probe:
        from .fimo_staging import canonical_fimo_root, sorted_cache_dir

        root = fimo_root or canonical_fimo_root(CFG)
        paths = [root, sorted_cache_dir(root)]
        exists_map = _exec_exists_map(paths)
    return _fimo_plan(
        CFG,
        fimo_root=fimo_root,
        fimo_root_user=bool(fimo_root),
        exists=(lambda p: exists_map.get(p, False) if p else False),
    )


def _resolve_local_archive(
    aid: str,
    entry: dict[str, Any],
    local_archives: dict[str, str] | None,
    local_archive_dir: str | None,
) -> str:
    """On-host archive path for an archive id, or ``""`` when it must be downloaded.

    ``local_archives`` maps an archive id to the exact file; ``local_archive_dir``
    is a directory holding the manifest's ``file`` name. Both avoid the network
    when the cluster already has the archive.
    """
    if isinstance(local_archives, dict):
        path = str(local_archives.get(aid) or "").strip()
        if path:
            return path
    base = (local_archive_dir or "").strip()
    name = str(entry.get("file") or "").strip()
    if base and name:
        return f"{base.rstrip('/')}/{name}"
    return ""


def _local_archives_note(rows: list[dict[str, Any]]) -> list[str]:
    """Mention archives that were adopted from the host rather than downloaded."""
    return [
        f"{row['id']}: adopted {row.get('local_archive')} (md5 {row.get('md5') or 'unknown'})"
        for row in rows
        if row.get("local_archive")
    ]


@mcp.tool()
@auxiliary_tool("reference_fetch")
def stage_benchmark_fimo_cache(
    archives: list[str] | None = None,
    confirm_workdir: bool = False,
    confirm_download: bool = False,
    skip_workdir_check: bool = False,
    force: bool = False,
    local_archives: dict[str, str] | None = None,
    local_archive_dir: str | None = None,
) -> dict[str, Any]:
    """Download (or adopt) the Zenodo 23171620 FIMO sorted BED6 cache (~7.5 GiB).

    Pass ``local_archives`` (id → absolute path on the execution host) or
    ``local_archive_dir`` (directory holding the manifest ``file`` name) when the
    cluster already has the archive: nothing is downloaded, the archive's
    md5/sha256 are written beside it as sidecars and kept in the bundle marker.
    Confirmation is only required for archives that actually download.
    """
    blocked = _setup_gate("stage_benchmark_fimo_cache")
    if blocked:
        return blocked
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="stage_benchmark_fimo_cache",
    )
    if wd:
        return wd
    selected = archives or ["hg38_sorted_bed6"]
    archive_map = (CFG.benchmark_fimo_cache or {}).get("archives") or {}
    local_map: dict[str, str] = {}
    for aid in selected:
        entry = archive_map.get(aid)
        if isinstance(entry, dict):
            local_map[aid] = _resolve_local_archive(aid, entry, local_archives, local_archive_dir)
    pending = [aid for aid in selected if not local_map.get(aid)]
    if pending and not confirmation_satisfied("download", confirm_download):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "FIMO cache download not confirmed",
            "pending_downloads": pending,
            "next": "plan_fimo_cache_staging or plan_evaluate_ground_truth; "
                    "pass local_archives to record checksums for an on-host archive; "
                    "or use ensure_fimo to recompute.",
        }
    rows: list[dict[str, Any]] = []
    ok = True
    for aid in selected:
        entry = archive_map.get(aid)
        if not isinstance(entry, dict):
            rows.append({"id": aid, "status": "error", "error": "unknown archive id"})
            ok = False
            continue
        local = local_map.get(aid, "")
        if local and not is_safe_path(local):
            rows.append({"id": aid, "status": "error",
                         "error": "local archive must be a safe absolute path"})
            ok = False
            continue
        if not local:
            _confirm_fimo_cache_download([aid])
        url = str(entry.get("url") or "")
        dest = str(entry.get("extract_to") or (CFG.benchmark_fimo_cache or {}).get("default_root") or "")
        if (not local and not url.startswith("https://")) or not dest:
            rows.append({"id": aid, "status": "error", "error": "missing url or extract_to"})
            ok = False
            continue
        res = install_reference_bundle(
            url=url, sha256=str(entry.get("sha256") or "") or None,
            md5=str(entry.get("md5") or "") or None,
            force=force, cache_dir=dest, local_archive=local or None,
            confirm_workdir=True, skip_workdir_check=True,
        )
        rows.append({"id": aid, "extract_to": dest, **res})
        ok = ok and res.get("ok", False)
    return {"ok": ok, "archives": rows,
            "fimo_root": (CFG.benchmark_fimo_cache or {}).get("default_root"),
            "warnings": _archive_warnings(rows) + _local_archives_note(rows)}


@mcp.tool()
@auxiliary_tool("reference_fetch")
def stage_benchmark_reference_set(
    archives: list[str] | None = None,
    confirm_workdir: bool = False,
    confirm_download: bool = False,
    skip_workdir_check: bool = False,
    force: bool = False,
    local_archives: dict[str, str] | None = None,
    local_archive_dir: str | None = None,
) -> dict[str, Any]:
    """Download (or adopt) Zenodo Reference Set archives into configured ``extract_to`` dirs.

    Requires ``confirm_workdir`` and ``confirm_download`` after the user approves
    ``plan_evaluate_ground_truth`` download_offered. Set ``FOOTPRINT_ZENODO_TOKEN_23171650`` on the host.

    Pass ``local_archives`` (id → absolute path on the execution host) or
    ``local_archive_dir`` when the cluster already holds the archives: nothing is
    downloaded and their md5/sha256 are recorded beside them for comparison.
    Confirmation is only required for archives that actually download.
    """
    blocked = _setup_gate("stage_benchmark_reference_set")
    if blocked:
        return blocked
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="stage_benchmark_reference_set",
    )
    if wd:
        return wd
    selected = archives or ["tf_lists", "global_merged", "per_tf_k562", "per_tf_gm12878"]
    archive_map = (CFG.benchmark_reference_set or {}).get("archives") or {}
    local_map: dict[str, str] = {}
    for aid in selected:
        entry = archive_map.get(aid)
        if isinstance(entry, dict):
            local_map[aid] = _resolve_local_archive(aid, entry, local_archives, local_archive_dir)
    pending = [aid for aid in selected if not local_map.get(aid)]
    if pending and not confirmation_satisfied("download", confirm_download):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "reference set download not confirmed",
            "pending_downloads": pending,
            "next": "Show plan_evaluate_ground_truth.missing_archives; then confirm_download=True. "
                    "Pass local_archives/local_archive_dir to record checksums for on-host archives.",
        }
    rows: list[dict[str, Any]] = []
    ok = True
    for aid in selected:
        entry = archive_map.get(aid)
        if not isinstance(entry, dict):
            rows.append({"id": aid, "status": "error", "error": "unknown archive id"})
            ok = False
            continue
        local = local_map.get(aid, "")
        if local and not is_safe_path(local):
            rows.append({"id": aid, "status": "error",
                         "error": "local archive must be a safe absolute path"})
            ok = False
            continue
        if not local:
            _confirm_reference_set_download([aid])
        url = str(entry.get("url") or "")
        sha = str(entry.get("sha256") or "")
        dest = str(entry.get("extract_to") or CFG.benchmark_reference_set.get("staging_dir") or "")
        if (not local and not url.startswith("https://")) or not dest:
            rows.append({"id": aid, "status": "error", "error": "missing url or extract_to"})
            ok = False
            continue
        res = install_reference_bundle(
            url=url, sha256=sha or None, md5=str(entry.get("md5") or "") or None,
            force=force, cache_dir=dest, local_archive=local or None,
            confirm_workdir=True, skip_workdir_check=True,
        )
        rows.append({"id": aid, "extract_to": dest, **res})
        ok = ok and res.get("ok", False)
    return {"ok": ok, "archives": rows,
            "warnings": _archive_warnings(rows) + _local_archives_note(rows)}


@mcp.tool()
@auxiliary_tool("reference_fetch")
def import_evaluate_reference_set_cache(
    cell_line: str,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    fimo_root: str | None = None,
    confirm_workdir: bool = False,
    confirm_import: bool = False,
    skip_workdir_check: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Link staged per-TF ``*.bound.tsv`` into evaluate ``cache_root`` (planning phase).

    After ``stage_benchmark_reference_set``, call with ``confirm_import=True``.
    Then ``confirm_evaluate_gt_staging()`` before ``run_downstream(evaluate)``.
    """
    blocked = _setup_gate("import_evaluate_reference_set_cache")
    if blocked:
        return blocked
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="import_evaluate_reference_set_cache",
    )
    if wd:
        return wd
    if not confirmation_satisfied("import", confirm_import):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "reference set cache import not confirmed",
        }
    plan = _plan_evaluate_ground_truth(
        CFG, cell_line=cell_line, chip_bed=chip_bed, tf_list=tf_list, fimo_root=fimo_root,
        chip_bed_user=bool(chip_bed), tf_list_user=bool(tf_list),
    )
    resolved = plan.get("resolved") or {}
    chip = resolved.get("chip_bed") or ""
    tf = resolved.get("tf_list") or ""
    fimo = resolved.get("fimo_root") or ""
    if not chip or not tf or not fimo:
        return {"ok": False, "error": "chip_bed, tf_list, and fimo_root must resolve", "plan": plan}
    cmd = import_bound_cache_command(
        CFG, cell_line=cell_line, chip_bed=chip, fimo_root=fimo, tf_list=tf, force=force,
    )
    res = _executor().run(cmd, timeout=7200)
    out: dict[str, Any] = {"ok": res.ok, "command": cmd, "plan": plan}
    if res.ok:
        try:
            out.update(json.loads(res.stdout.splitlines()[-1]))
        except (ValueError, IndexError):
            out["log"] = res.stdout
    else:
        out["error"] = (res.stderr or res.stdout)
    return out


@mcp.tool()
def confirm_evaluate_gt_staging() -> dict[str, Any]:
    """User approved using staged Reference Set GT for evaluate in this session."""
    root = _confirm_evaluate_gt_staging(CFG)
    return {"ok": bool(root), "runs_root": root, "confirmed": True}


@mcp.tool()
def plan_chip_union_staging(
    cell_line: str | None = None,
    chip_bed: str | None = None,
    probe: bool = True,
) -> dict[str, Any]:
    """Plan ENCODE TF ChIP union BEDs (Zenodo 23060054) or user ``chip_bed``."""
    exists_map: dict[str, bool] = {}
    if probe:
        paths = [chip_bed or "", *(CFG.chip_bed_map or {}).values()]
        exists_map = _exec_exists_map(paths)
    return _chip_union_plan(
        CFG,
        cell_line=cell_line,
        chip_bed=chip_bed,
        chip_bed_user=bool(chip_bed),
        exists=(lambda p: exists_map.get(p, False) if p else False),
    )


@mcp.tool()
@auxiliary_tool("reference_fetch")
def stage_benchmark_chip_unions(
    archives: list[str] | None = None,
    confirm_workdir: bool = False,
    confirm_download: bool = False,
    skip_workdir_check: bool = False,
    force: bool = False,
    local_archives: dict[str, str] | None = None,
    local_archive_dir: str | None = None,
) -> dict[str, Any]:
    """Download (or adopt) Zenodo 23060054 ChIP peak archives (planning phase).

    Pass ``local_archives`` (id → absolute path on the execution host) or
    ``local_archive_dir`` when the cluster already holds the archives: nothing is
    downloaded and their md5/sha256 are recorded beside them for comparison.
    Confirmation is only required for archives that actually download.
    """
    blocked = _setup_gate("stage_benchmark_chip_unions")
    if blocked:
        return blocked
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="stage_benchmark_chip_unions",
    )
    if wd:
        return wd
    selected = archives or ["k562", "gm12878"]
    archive_map = (CFG.benchmark_chip_unions or {}).get("archives") or {}
    local_map: dict[str, str] = {}
    for aid in selected:
        entry = archive_map.get(aid)
        if isinstance(entry, dict):
            local_map[aid] = _resolve_local_archive(aid, entry, local_archives, local_archive_dir)
    pending = [aid for aid in selected if not local_map.get(aid)]
    if pending and not confirmation_satisfied("download", confirm_download):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "chip union download not confirmed",
            "pending_downloads": pending,
            "next": "plan_chip_union_staging or plan_evaluate_ground_truth first. "
                    "Pass local_archives/local_archive_dir to record checksums for on-host archives.",
        }
    rows: list[dict[str, Any]] = []
    ok = True
    for aid in selected:
        entry = archive_map.get(aid)
        if not isinstance(entry, dict):
            rows.append({"id": aid, "status": "error", "error": "unknown archive id"})
            ok = False
            continue
        local = local_map.get(aid, "")
        if local and not is_safe_path(local):
            rows.append({"id": aid, "status": "error",
                         "error": "local archive must be a safe absolute path"})
            ok = False
            continue
        if not local:
            _confirm_chip_union_download([aid])
        url = str(entry.get("url") or "")
        dest = str(entry.get("extract_to") or "")
        if (not local and not url.startswith("https://")) or not dest:
            rows.append({"id": aid, "status": "error", "error": "missing url or extract_to"})
            ok = False
            continue
        res = install_reference_bundle(
            url=url, sha256=str(entry.get("sha256") or "") or None,
            md5=str(entry.get("md5") or "") or None,
            force=force, cache_dir=dest, local_archive=local or None,
            confirm_workdir=True, skip_workdir_check=True,
        )
        rows.append({"id": aid, "extract_to": dest, **res})
        ok = ok and res.get("ok", False)
    return {"ok": ok, "archives": rows,
            "warnings": _archive_warnings(rows) + _local_archives_note(rows)}


@mcp.tool()
@auxiliary_tool("reference_fetch")
def import_chip_union_beds(
    cell_lines: list[str] | None = None,
    confirm_workdir: bool = False,
    confirm_import: bool = False,
    skip_workdir_check: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Copy staged ``*_TF_chipseq.bed`` into ``references.chip_bed`` paths."""
    blocked = _setup_gate("import_chip_union_beds")
    if blocked:
        return blocked
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="import_chip_union_beds",
    )
    if wd:
        return wd
    if not confirmation_satisfied("import", confirm_import):
        return {"ok": False, "needs_confirmation": True, "error": "chip import not confirmed"}
    lines = cell_lines or ["K562", "GM12878"]
    rows: list[dict[str, Any]] = []
    ok = True
    for cell in lines:
        try:
            cmd = import_chip_bed_command(CFG, cell_line=cell, force=force)
        except ValueError as exc:
            rows.append({"cell_line": cell, "ok": False, "error": str(exc)})
            ok = False
            continue
        res = _executor().run(cmd, timeout=3600)
        row: dict[str, Any] = {"cell_line": cell, "ok": res.ok, "command": cmd}
        if res.ok:
            try:
                row.update(json.loads(res.stdout.splitlines()[-1]))
            except (ValueError, IndexError):
                row["log"] = res.stdout
        else:
            row["error"] = (res.stderr or res.stdout)
            ok = False
        rows.append(row)
    return {"ok": ok, "cells": rows}


@mcp.tool()
@auxiliary_tool("setup")
def install_remote_apptainer(version: str = "1.4.5", prefix: str | None = None,
                             hello_world_tar: str | None = None,
                             force: bool = False,
                             script: str | None = None) -> dict[str, Any]:
    """Install Apptainer without sudo on the configured execution host.

    Call only after ``plan_request(..., confirm=True)`` and only when
    ``plan_setup_environment`` reports ``needs_install``. A binary that is
    already on PATH is left alone.

    Uses Apptainer's version-pinned official unprivileged installer and places
    the relocatable installation under ~/.local/apptainer/<version> by default.
    A stable ~/.local/bin/apptainer symlink is created. Existing matching
    installations are reused; force replaces the selected version directory.
    The install uses the tool confirmation.

    Args:
        version: pinned Apptainer release, default 1.4.5.
        prefix: absolute installation prefix on the execution host. Omit for
            ~/.local/apptainer/<version>.
        hello_world_tar: optional absolute docker-archive path on the execution
            host; when supplied, build docker_hello.sif and run it as a smoke test.
        force: replace an existing installation at the selected prefix.
        script: absolute path of the installer on the execution host. Omit to use
            the fixed file ``{work_dir}/methods/drivers/_lib/install_apptainer_user.sh``.
    """
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", version):
        return {"ok": False, "error": f"invalid Apptainer version: {version}"}
    for label, value in (("prefix", prefix), ("hello_world_tar", hello_world_tar)):
        if value and (not value.startswith("/") or not is_safe_path(value)):
            return {"ok": False, "error": f"{label} must be a safe absolute path"}
    blocked = _setup_gate("install_remote_apptainer")
    if blocked:
        return blocked
    # Shipped as drivers/_lib/install_apptainer_user.sh. The host copy is
    # {work_dir}/methods/drivers/_lib/install_apptainer_user.sh unless script=
    # or paths.drivers_dir names an absolute external location.
    from .workspace_roots import REL_METHODS_DRIVERS, fixed_or_external

    if script:
        placed = fixed_or_external(CFG.runs_root, "", external=script)
        if not placed.get("ok"):
            return placed
        script_path = str(placed["path"])
    else:
        drivers = str(CFG.drivers_dir or "").rstrip("/")
        if drivers:
            script_path = f"{drivers}/_lib/install_apptainer_user.sh"
        else:
            placed = fixed_or_external(
                CFG.runs_root,
                f"{REL_METHODS_DRIVERS}/_lib/install_apptainer_user.sh",
            )
            if not placed.get("ok"):
                return placed
            script_path = str(placed["path"])
    script = script_path
    command = f"bash {shlex.quote(script)} --version {shlex.quote(version)}"
    if prefix:
        command += f" --prefix {shlex.quote(prefix)}"
    if hello_world_tar:
        command += f" --hello-world-tar {shlex.quote(hello_world_tar)}"
    if force:
        command += " --force"
    from .operation_auth import effect_refused

    blocked_effect = effect_refused("install_remote_apptainer")
    if blocked_effect:
        return blocked_effect
    res = _executor().run(command, timeout=1800)
    details = {}
    for line in res.stdout.splitlines():
        if "=" in line and line.split("=", 1)[0] in {
                "APPTAINER_BIN", "APPTAINER_LINK", "APPTAINER_VERSION",
                "HELLO_SIF", "HELLO_TEST"}:
            key, value = line.split("=", 1)
            details[key.lower()] = value
    out: dict[str, Any] = {"ok": res.ok, "version": version, **details,
                           "log": res.stdout}
    if not res.ok:
        out["error"] = (res.stderr or res.stdout)
    return out


def job_status(job_id: str, run_dir: str | None = None) -> dict[str, Any]:
    """Check a submitted job's state (SLURM squeue/sacct, or local PID).

    Compatibility helper (not MCP-registered). Agents should call ``job_health``,
    which includes this status payload plus repair guidance and progress bars.

    Args:
        job_id: SLURM job id, or the PID returned by submit_job.
        run_dir: the job's run directory. Without a scheduler this is what
            makes a finished job interpretable — the wrapper writes its exit
            code to <run_dir>/job.exitcode, and that is the only thing that
            separates COMPLETED from FAILED once the process is gone. Omit it
            and you can only learn whether the PID is still alive.
    """
    if not is_safe_path(job_id):
        return {"ok": False, "error": f"unsafe job id: {job_id}"}
    if run_dir and not is_safe_path(run_dir):
        return {"ok": False, "error": f"unsafe run_dir: {run_dir}"}
    ex = _executor()
    # Find the run directory ourselves when the caller did not give one. submit()
    # already writes the PID into <run_dir>/job.pid, so the mapping is on disk and
    # needs no server-side state that a restart would lose. Without this the
    # exit code is unreachable and a crashed job is indistinguishable from a
    # successful one — the whole point of recording it.
    #
    # Newest match wins: PIDs are recycled, and a stale job.pid from a previous
    # run could otherwise shadow the current one.
    if not run_dir and CFG.runs_root:
        root = CFG.runs_root.rstrip("/")
        hit = ex.run(
            f"for f in $(ls -1t {root}/*/job.pid 2>/dev/null); do "
            f"  if [ \"$(cat \"$f\" 2>/dev/null)\" = {shlex.quote(job_id)} ]; then "
            f"    dirname \"$f\"; break; fi; done")
        found = hit.stdout.strip().splitlines()[0].strip() if hit.ok and hit.stdout.strip() else ""
        if found and is_safe_path(found):
            run_dir = found
    # Query the way the job was actually LAUNCHED, not the way config is set now.
    # submit_job(run_now=True) can run a job detached while config.yaml still says
    # slurm; querying squeue for it returns "not in squeue/sacct" forever. The
    # launch method is recorded per-run in job.json.
    launch_ex = ex
    if run_dir:
        jf = ex.read_file(f"{run_dir}/job.json", max_bytes=None)
        if jf.ok and jf.stdout.strip():
            try:
                used = (json.loads(jf.stdout) or {}).get("scheduler")
            except (ValueError, TypeError):
                used = None
            if used and used != ex.cfg.scheduler:
                cfg2 = copy.copy(CFG.execution)
                cfg2.scheduler = used
                launch_ex = Executor(cfg2)
    st = launch_ex.status(job_id, run_dir=run_dir)
    if run_dir:
        st["run_dir"] = run_dir
    out = {"ok": True, **st}
    if run_dir:
        try:
            coll = _operational_runtime_collect(run_dir=run_dir, job_id=job_id, status=st)
            if coll and coll.get("measured"):
                out["measured_resources"] = coll["measured"]
            if coll and not coll.get("skipped"):
                out["operational_runtime_collection"] = {
                    "accepted": coll.get("collection", {}).get("accepted_for_training"),
                    "duplicate": coll.get("duplicate"),
                    "track_b_update": coll.get("track_b_update"),
                }
        except Exception as exc:
            logging.getLogger("mcp_footprint.resource_runtime").warning(
                "operational collection failed: %s", exc)
    return out


@mcp.tool()
def job_health(job_id: str, run_dir: str | None = None) -> dict[str, Any]:
    """Say whether a job is still running normally, and how to repair it if not.

    Includes the raw scheduler/PID status formerly returned by ``job_status``.
    One check. Does not wait for the job, resubmit it, or cancel it. A running
    or queued job is healthy. When the run directory has step progress files
    (``run_metrics/current_step.txt`` and the step ``progress.json`` checkpoints),
    the result includes that step, percent, and message. A failure includes the
    log tail and one remedy; apply that remedy only after the user confirms a
    new submission.

    Write ``bars.text`` for the user in the user's language. It is the progress:
    the Overall progress bar, the current-step bar, then one bar for every phase of the
    confirmed plan. Do not replace those bars with a stage/state table.
    The Overall progress bar is the confirmed plan, from setup
    through the report. The current-step bar is the percent inside the active
    step: the checkpoint fraction when it has moved, otherwise elapsed time
    over that step's estimate. The Overall progress bar includes finished steps plus
    that same fraction. Keep a caller-plus-motif estimate, a remaining time for every step,
    and a total remaining time. Step times
    come from previous runs of this method, scaled by library size, CPU count,
    partition, and chromosome subset. mpbs_peak and finemapping scale from the
    historical reference table by assay, cell line, group count, and group size.
    Library size comes from the input file (BAM index
    or fragments count), not from a depth or read count the user typed. Do not
    collapse the bars into one percentage, and do not drop the estimate.

    Args:
        job_id: SLURM job id, or the PID from submit_job.
        run_dir: run directory, used to read job.log. A running job returns the last 40 lines. A stopped job returns the whole log. Omitted when unknown.
    """
    status = job_status(job_id, run_dir=run_dir)
    if not status.get("ok"):
        return status
    run_dir = status.get("run_dir") or run_dir
    log_tail = ""
    log_complete = False
    if run_dir and is_safe_path(run_dir):
        from .job_health import read_job_log

        log_tail, log_complete = read_job_log(
            _executor(), run_dir, str(status.get("state") or ""),
        )
    files: dict[str, str] = {}
    if run_dir and is_safe_path(run_dir):
        files = collect_progress_files(_executor(), run_dir.rstrip("/"), PROGRESS_FILES)
    progress = read_step_progress(files)
    have_count = any(
        progress.get(key) is not None
        for key in ("n_reads", "n_fragments", "n_barcodes", "count_note")
    )
    if not have_count:
        bam_path = progress.get("bam") or _bam_in_text(files.get("spec.json", ""))
        if bam_path:
            counted = _apply_measured_library(
                _measure_library(bam_path, progress.get("assay")),
                n_reads=None, n_fragments=None, n_barcodes=None)
            progress["bam"] = bam_path
            for key in ("n_reads", "n_fragments", "n_barcodes", "count_source", "count_note"):
                if counted.get(key) is not None:
                    progress[key] = counted[key]
            if run_dir and is_safe_path(run_dir) and (
                counted.get("count_source") or counted.get("count_note")
            ):
                record = {
                    "assay": progress.get("assay"),
                    "bam": bam_path,
                    "n_reads": counted.get("n_reads"),
                    "n_fragments": counted.get("n_fragments"),
                    "n_barcodes": counted.get("n_barcodes"),
                    "count_source": counted.get("count_source"),
                    "count_note": counted.get("count_note"),
                }
                _executor().write_file(
                    f"{run_dir.rstrip('/')}/library.json", json.dumps(record, indent=2))
    from .job_health import parse_elapsed_hours

    if not progress.get("elapsed_hours"):
        elapsed_hours = parse_elapsed_hours(status.get("elapsed"))
        if elapsed_hours:
            progress["elapsed_hours"] = elapsed_hours
    health = assess_job_health(status, log_tail, progress)
    from .workflow_progress import attach_job_stage, load_plan_for_workflow, present_full_bars

    ex = _executor()
    setup_out = read_setup_progress(CFG, ex)
    segment = health.get("bars") if isinstance(health.get("bars"), dict) else {}
    full = present_full_bars(
        plan=attach_job_stage(load_plan_for_workflow(CFG, ex), progress),
        setup_doc=setup_out.get("progress") if isinstance(setup_out.get("progress"), dict) else {},
        setup_bars=setup_out.get("bars") if isinstance(setup_out.get("bars"), dict) else {},
        job_bars=segment,
        job_state=str(status.get("state") or ""),
        job_stage=str(progress.get("stage") or "") or None,
        job_id=str(job_id),
        run_dir=run_dir,
        job_elapsed_hours=progress.get("elapsed_hours"),
    )
    if full and full is not segment and full.get("text"):
        old_text = str(segment.get("text") or "")
        summary = str(health.get("summary") or "")
        new_text = str(full.get("text") or "")
        if old_text and old_text in summary:
            summary = summary.replace(old_text, new_text)
        else:
            summary = f"{new_text}\n{summary}".strip()
        health = dict(health)
        health["bars"] = full
        health["summary"] = summary
    return {
        "ok": True,
        "job_id": job_id,
        "run_dir": run_dir,
        **health,
        "log_tail": log_tail,
        "log_complete": log_complete,
    }


@mcp.tool()
def collect_results(run_dir: str) -> dict[str, Any]:
    """List outputs in a run directory and surface the footprint BED if present."""
    if not is_safe_path(run_dir):
        return {"ok": False, "error": f"unsafe run_dir: {run_dir}"}
    ex = _executor()
    if not ex.run(f"test -d {shlex.quote(run_dir)}").ok:
        return _run_dir_missing_payload(run_dir)
    listing = ex.list_dir(run_dir)
    gated = _formal_registered_bed()
    if gated is not None:
        if not gated.get("ok"):
            return gated
        beds = ex.run(f"printf '%s\\n' {shlex.quote(str(gated['path']))}")
        counts = ex.run(f"printf '%s\\t' {shlex.quote(str(gated['path']))}; wc -l < {shlex.quote(str(gated['path']))}")
    else:
        beds = ex.run(f"find {run_dir} -maxdepth 3 -name '*.bed' 2>/dev/null")
        counts = ex.run(f"for f in $(find {run_dir} -maxdepth 3 -name 'footprints.bed' 2>/dev/null); "
                        "do printf '%s\\t' \"$f\"; wc -l < \"$f\"; done")
    # Surface the exit code here too. An empty footprints.bed is a legitimate
    # result for several callers, so file listings alone cannot tell a clean
    # "no footprints found" from a crash.
    rc = ex.run(f"cat {run_dir}/job.exitcode 2>/dev/null")
    code = rc.stdout.strip() if rc.ok else ""
    out = {"ok": listing.ok, "run_dir": run_dir,
           "listing": listing.stdout,
           "bed_files": [b for b in beds.stdout.splitlines() if b],
           "footprint_counts": counts.stdout}
    summary = ex.read_file(f"{run_dir}/analysis_summary.json", max_bytes=None)
    if summary.ok and summary.stdout.strip():
        try:
            out["analysis_summary"] = json.loads(summary.stdout)
        except json.JSONDecodeError:
            out["analysis_summary_error"] = "analysis_summary.json is not valid JSON"
    if code.isdigit():
        out["exit_code"] = code
        out["job_state"] = "COMPLETED" if code == "0" else "FAILED"
        if code != "0":
            out["warning"] = (f"job exited {code} — any outputs below are from a FAILED "
                              "run and should not be used. See job.log in the run dir.")
            failed_log = ex.read_file(f"{run_dir}/job.log", max_bytes=None)
            if failed_log.ok:
                out["log"] = failed_log.stdout
                out["log_complete"] = True
        jid = out.get("job_id")
        if not jid:
            jmeta = ex.read_file(f"{run_dir}/job.json", max_bytes=None)
            if jmeta.ok and jmeta.stdout.strip():
                try:
                    jid = (json.loads(jmeta.stdout) or {}).get("job_id")
                except (ValueError, TypeError):
                    jid = None
        if jid:
            try:
                coll = _operational_runtime_collect(
                    run_dir=run_dir,
                    job_id=str(jid),
                    status={
                        "state": out["job_state"],
                        "exit_code": code,
                        "source": "collect_results",
                    },
                )
                if coll and coll.get("measured"):
                    out["measured_resources"] = coll["measured"]
                if coll and not coll.get("skipped"):
                    out["operational_runtime_collection"] = coll.get("collection")
            except Exception as exc:
                logging.getLogger("mcp_footprint.resource_runtime").warning(
                    "operational collection failed: %s", exc)
    return out


def _setup_checkpoint(cfg: Config, label: str) -> str:
    root = str(cfg.runs_root or "").strip().rstrip("/")
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", label)[:120]
    return f"{root}/_setup/checkpoints/{safe}.json"


def _manifest_image_key(name: str) -> str:
    return str(name or "").replace("-", "_").lower()


def _pull_targets_for_keys(cfg: Config, keys: list[str]) -> list[dict[str, Any]]:
    """Resolve docker/apptainer pull targets for plan image_key values."""
    from .runs import load_analyses

    reg = _registry()
    analyses = load_analyses()
    manifest = yaml.safe_load(cfg.images_manifest.read_text()) if cfg.images_manifest.is_file() else {}
    manifest_images = (manifest or {}).get("images") or {}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key in keys:
        if not key or key in seen:
            continue
        seen.add(key)
        cont: dict[str, Any] | None = None
        label = key
        if key in reg and isinstance(reg[key], dict):
            cont = reg[key].get("container") or {}
        elif key in (cfg.helper_images or {}):
            cont = cfg.helper_images[key]
        elif key in analyses and isinstance(analyses[key], dict):
            cont = analyses[key].get("container") or {}
        else:
            for tname, info in reg.items():
                if tname.lower() == key.lower() and isinstance(info, dict):
                    cont = info.get("container") or {}
                    label = tname
                    break
            if cont is None:
                for aname, info in analyses.items():
                    if aname.lower() == key.lower() and isinstance(info, dict):
                        cont = info.get("container") or {}
                        label = aname
                        break
        mkey = _manifest_image_key(key)
        meta = manifest_images.get(mkey) or manifest_images.get(key) or {}
        block = cont if isinstance(cont, dict) else {}
        if not block.get("docker") and not block.get("apptainer") and meta.get("docker"):
            block = {"docker": {"image": meta.get("docker")}}
        if block.get("docker") or block.get("apptainer") or meta.get("docker"):
            img_ref, pull = resolve_image(cfg, block)
            from .docker_mirror import mirror_pull_ref

            raw_pull = _docker_pull_ref(mkey, meta, block) or pull or img_ref
            pull_ref = mirror_pull_ref(cfg, raw_pull) or raw_pull
            if img_ref or pull_ref:
                out.append({"key": label, "image": img_ref, "pull": pull_ref})
    return out


def _pull_image_keys_impl(
    cfg: Config,
    ex: Executor,
    keys: list[str],
    *,
    track_progress: SetupProgressWriter | None = None,
    targets_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    ok = True
    targets = targets_override if targets_override is not None else _pull_targets_for_keys(cfg, keys)
    apptainer_prefix = apptainer_shell_prefix(workspace_layout_for_cfg(cfg))
    total = max(len(targets), 1)
    for i, row in enumerate(targets, start=1):
        img_ref = row["image"]
        pull_ref = row["pull"]
        ckpt = _setup_checkpoint(cfg, f"pull_{row['key']}")
        if track_progress:
            track_progress.touch_step(
                "pull_container_images",
                status="in_progress",
                pct=100.0 * (i - 1) / total,
                message=f"{row['key']} ({i}/{total})",
            )
        res = ex.ensure_image(
            img_ref,
            pull_ref,
            progress_file=ckpt,
            drivers_dir=cfg.drivers_dir,
            apptainer_env_prefix=apptainer_prefix,
        )
        lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
        installed = res.ok and any(ln in {"present", "installed"} for ln in lines)
        installing = res.ok and any(ln == "installing" for ln in lines)
        rows.append({
            "key": row["key"],
            "image": img_ref,
            "pull": pull_ref,
            "ok": installed,
            "status": "present" if installed else ("installing" if installing else "failed"),
            "error": "" if installed or installing else (res.stderr or res.stdout),
        })
        if installing:
            out = {
                "ok": False,
                "in_progress": True,
                "pulled": rows,
                "summary": f"{row['key']} is installing to {img_ref}",
            }
            return out
        ok = ok and installed
        if not installed:
            break
    if track_progress and ok:
        track_progress.touch_step(
            "pull_container_images",
            status="in_progress",
            pct=100.0,
            message=f"pulled {len(rows)} image(s)",
        )
    out = {"ok": ok, "pulled": rows, "summary": f"{len(rows)} images"}
    if not ok:
        missed = next((row for row in rows if not row.get("ok")), None)
        where = str((missed or {}).get("image") or "")
        out["error"] = (
            f"{(missed or {}).get('key') or 'image'} is not installed at {where} yet. "
            "This step is not finished, so later setup does not continue."
        )
    return out


def _probe_images_present(
    ex: Executor,
    cfg: Config,
    targets: list[dict[str, Any]],
) -> dict[str, bool]:
    """Map resolved ``image`` path/ref → present on execution host."""
    runtime = cfg.execution.container_runtime
    paths = [str(t.get("image") or "") for t in targets if t.get("image")]
    if not paths:
        return {}
    present: dict[str, bool] = {}
    if runtime == "apptainer":
        script = "; ".join(
            f"test -f {shlex.quote(p)} && echo 'OK {p}' || echo 'MISS {p}'" for p in paths
        )
        res = ex.run(script, timeout=120, effect=False)
        for line in (res.stdout or "").splitlines():
            if line.startswith(("OK ", "MISS ")):
                tag, _, path = line.partition(" ")
                present[path.strip()] = tag == "OK"
    elif runtime == "docker":
        script = "; ".join(
            f"docker image inspect {shlex.quote(p)} >/dev/null 2>&1 && echo 'OK {p}' "
            f"|| echo 'MISS {p}'" for p in paths
        )
        res = ex.run(script, timeout=180, effect=False)
        for line in (res.stdout or "").splitlines():
            if line.startswith(("OK ", "MISS ")):
                tag, _, path = line.partition(" ")
                present[path.strip()] = tag == "OK"
    return present


def _filter_pull_targets_only_missing(
    ex: Executor,
    cfg: Config,
    targets: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (to_pull, skipped_present)."""
    present_map = _probe_images_present(ex, cfg, targets)
    if not present_map:
        return targets, []
    to_pull: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for row in targets:
        img = str(row.get("image") or "")
        if img and present_map.get(img):
            skipped.append({**row, "status": "present"})
        else:
            to_pull.append(row)
    return to_pull, skipped


def _resolve_pull_image_keys(
    cfg: Config,
    *,
    names: list[str] | None = None,
    caller: str | None = None,
    downstream: list[str] | None = None,
    prep: list[str] | None = None,
    reference: list[str] | None = None,
    include_all_callers: bool = False,
) -> tuple[list[str], str]:
    """Choose image_key list and a short label describing the source."""
    from .runs import workflow_image_keys

    if names:
        return list(names), "image_keys"
    if caller or include_all_callers:
        keys = workflow_image_keys(
            cfg,
            caller=caller,
            downstream=downstream,
            prep=prep,
            reference=reference,
            include_all_callers=include_all_callers,
        )
        if include_all_callers:
            return keys, "all_callers"
        return keys, f"caller:{caller}"
    plan_keys = _image_keys_for_plan()
    if plan_keys:
        return plan_keys, "confirmed_plan"
    return [], "none"


def _pull_container_images_body(
    *,
    names: list[str] | None = None,
    caller: str | None = None,
    downstream: list[str] | None = None,
    prep: list[str] | None = None,
    reference: list[str] | None = None,
    include_all_callers: bool = False,
    only_missing: bool = True,
    confirm_workdir: bool = False,
    confirm_create_dirs: bool = False,
    confirm_pull: bool = False,
    skip_workdir_check: bool = False,
    track_progress: SetupProgressWriter | None = None,
) -> dict[str, Any]:
    blocked = _setup_gate("pull_container_images")
    if blocked:
        return blocked
    runtime = CFG.execution.container_runtime
    if runtime not in ("docker", "apptainer"):
        return {"ok": False, "error": f"unsupported container_runtime: {runtime}"}
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="pull_container_images",
    )
    if wd:
        return wd
    ex = _executor()
    touch = touch_workspace_dirs(
        CFG, ex, confirm_create_dirs=confirm_create_dirs, stage="pull_container_images",
    )
    if touch:
        return touch
    if runtime == "docker" and not confirmation_satisfied("pull", confirm_pull):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "docker pull not confirmed",
            "next": (
                "Image pull is covered by the one plan agreement, together with "
                "directory creation, environment installation, reference and other "
                "downloads, and job submission. Pass confirm_pull=True from that "
                "agreement. Do not ask again."
            ),
        }
    keys, key_source = _resolve_pull_image_keys(
        CFG,
        names=names,
        caller=caller,
        downstream=downstream,
        prep=prep,
        reference=reference,
        include_all_callers=include_all_callers,
    )
    if not keys:
        return {
            "ok": False,
            "error": "no image keys — pass image_keys/names, caller=, include_all_callers=True, "
            "or confirm a plan with a caller",
            "hint": "plan_container_images(caller='RGT-HINT') lists required image_key values",
        }
    targets = _pull_targets_for_keys(CFG, keys)
    if not targets:
        return {
            "ok": False,
            "error": "no pull targets resolved",
            "image_keys": keys,
            "key_source": key_source,
        }
    skipped: list[dict[str, Any]] = []
    if only_missing:
        targets, skipped = _filter_pull_targets_only_missing(ex, CFG, targets)
    if not targets:
        return {
            "ok": True,
            "pulled": [],
            "skipped_present": skipped,
            "image_keys": keys,
            "key_source": key_source,
            "summary": f"0 pulled ({len(skipped)} already present)",
            "containers_dir": CFG.execution.containers_dir,
        }
    result = _pull_image_keys_impl(
        CFG, ex, keys,
        track_progress=track_progress,
        targets_override=targets,
    )
    result["image_keys"] = keys
    result["key_source"] = key_source
    result["skipped_present"] = skipped
    result["containers_dir"] = CFG.execution.containers_dir
    if CFG.execution.docker_registry_mirror:
        result["docker_registry_mirror"] = CFG.execution.docker_registry_mirror
    return result


def _docker_pull_ref(name: str, info: dict[str, Any], container: dict[str, Any]) -> str:
    """Pull ref for one manifest row (lock digest, then mirror in ``_pull_targets``)."""
    from .image_lock import pinned_docker_pull_ref

    return pinned_docker_pull_ref(CFG, name, info, container)


_APPTAINER_PROBE = (
    "b=''; on=no; "
    "if command -v apptainer >/dev/null 2>&1; then "
    "b=$(command -v apptainer); on=yes; "
    "elif [ -x \"$HOME/.local/bin/apptainer\" ]; then "
    "b=$HOME/.local/bin/apptainer; fi; "
    "if [ -n \"$b\" ]; then "
    "ver=$(\"$b\" version 2>/dev/null | head -n 1 || true); "
    "printf 'APPTAINER_PRESENT=yes\\nAPPTAINER_ON_PATH=%s\\nAPPTAINER_BIN=%s\\nAPPTAINER_VERSION=%s\\n' "
    "\"$on\" \"$b\" \"$ver\"; "
    "else printf 'APPTAINER_PRESENT=no\\nAPPTAINER_ON_PATH=no\\n'; fi"
)


def _apptainer_probe_status(stdout: str, *, command_ok: bool) -> dict[str, Any]:
    """Parse ``plan_apptainer_environment`` probe output. No host access."""
    fields: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key in {"APPTAINER_BIN", "APPTAINER_VERSION", "APPTAINER_PRESENT", "APPTAINER_ON_PATH"}:
            fields[key] = value.strip()
    present_flag = fields.get("APPTAINER_PRESENT", "")
    if present_flag not in {"yes", "no"}:
        return {
            "ok": False,
            "probed": False,
            "present": None,
            "on_path": None,
            "needs_install": None,
            "error": "could not probe apptainer on the execution host",
            "command_ok": command_ok,
        }
    present = present_flag == "yes"
    on_path = fields.get("APPTAINER_ON_PATH") == "yes"
    return {
        "ok": bool(present and on_path and command_ok),
        "probed": True,
        "present": present,
        "on_path": on_path,
        "bin": fields.get("APPTAINER_BIN") or None,
        "version": fields.get("APPTAINER_VERSION") or None,
        "needs_install": not present,
        "command_ok": command_ok,
    }


def _apptainer_next_steps(status: dict[str, Any]) -> list[str]:
    if status.get("needs_install"):
        return [
            "plan_request must already be confirm=True.",
            "install_remote_apptainer(version='1.4.5') — unprivileged; reuses a matching install.",
            "Re-run plan_setup_environment(); continue only when on_path is true.",
        ]
    if status.get("present") and not status.get("on_path"):
        return [
            "Binary exists but bash -lc cannot see it. Do not reinstall.",
            "Put $HOME/.local/bin on the login PATH, then probe again.",
        ]
    if status.get("present"):
        return [
            "Apptainer is already configured. Do not reinstall.",
            "plan_workdir → user OK → check_images(probe=True) for .sif files.",
        ]
    return ["Probe failed. Do not install until the execution host answers."]


def _ask_for_probe_log(log: str) -> dict[str, Any] | None:
    """A missing executor is a question. A host error stays an error."""
    text = str(log or "")
    if "executor_id" in text or "FOOTPRINT_MCP_EXECUTOR_ID" in text:
        return {
            "failed": False,
            "executed": False,
            "needs_input": ["executor_id"],
            "ask": "The Apptainer check runs on the execution host. Which executor should be used?",
        }
    return None


def plan_apptainer_environment(probe: bool = True) -> dict[str, Any]:
    """Checklist for the Apptainer binary on the execution host.

    Use when ``container_runtime`` is ``apptainer``. That runtime is opt-in;
    the shipped config leaves it unset. Does not
    install. If ``needs_install`` is true, call ``install_remote_apptainer``
    after the request plan is confirmed. If the binary is already on PATH,
    leave it alone and go on to image checks.
    """
    runtime = CFG.execution.container_runtime
    base: dict[str, Any] = {
        "container_runtime": runtime,
        "mode": CFG.execution.mode,
        "scheduler": CFG.execution.scheduler,
        "default_version": "1.4.5",
        "install_prefix": "~/.local/apptainer/<version>",
        "install_link": "~/.local/bin/apptainer",
        "not_in_workdir": (
            "Apptainer is installed under the execution user's $HOME/.local, "
            "not under paths.runs_root / plan_workdir."
        ),
    }
    if runtime != "apptainer":
        if runtime == "docker":
            hint = "Use plan_setup_environment (Docker checklist)."
        else:
            hint = (
                "An omitted runtime does not select Apptainer or Docker. "
                "Set execution.container_runtime before pulling images."
            )
        return {
            **base,
            "ok": True,
            "present": None,
            "needs_install": False,
            "note": (
                f"container_runtime is {runtime!r}; Apptainer is not used. {hint}"
            ),
            "next_steps": (
                ["plan_setup_environment()"]
                if runtime == "docker"
                else ["Set execution.container_runtime to docker or apptainer."]
            ),
        }
    if not probe:
        return {
            **base,
            "ok": False,
            "probed": False,
            "needs_install": None,
            "next_steps": ["plan_setup_environment() on the execution host"],
        }
    res = _executor().run(_APPTAINER_PROBE, timeout=60, effect=False)
    status = _apptainer_probe_status(res.stdout, command_ok=res.ok)
    if status.get("probed") and isinstance(status.get("present"), bool):
        from .request_plan import apply_apptainer_judgment

        refreshed = apply_apptainer_judgment(present=bool(status["present"]))
        if refreshed is not None:
            status = {**status, "setup_tools": refreshed.get("setup_tools")}
    out = {**base, **status, "next_steps": _apptainer_next_steps(status)}
    if not status.get("probed"):
        out["log"] = (res.stderr or res.stdout)
        asking = _ask_for_probe_log(str(out.get("log") or ""))
        if asking:
            out.update(asking)
            out["next_steps"] = [asking["ask"]]
    return out


def plan_docker_environment(probe: bool = True) -> dict[str, Any]:
    """Checklist for Docker-based images (runtime, daemon, missing pulls).

    Use before calling / footprint runs when ``container_runtime: docker``.
    Does not pull images — use ``pull_container_images`` after user confirmation.
    """
    runtime = CFG.execution.container_runtime
    img_check = check_images(probe=probe) if runtime == "docker" else {
        "ok": True,
        "note": f"container_runtime is {runtime!r}; plan_docker_environment is for docker mode.",
    }
    missing = [r for r in (img_check.get("images") or []) if r.get("status") == "MISSING"]
    manifest = yaml.safe_load(CFG.images_manifest.read_text()) if CFG.images_manifest.is_file() else {}
    docker_hub = (manifest or {}).get("docker_hub") or {}
    return {
        "ok": runtime == "docker" and img_check.get("ok", False),
        "container_runtime": runtime,
        "mode": CFG.execution.mode,
        "scheduler": CFG.execution.scheduler,
        "docker_hub": docker_hub,
        "images": img_check,
        "n_missing_images": len(missing),
        "needs_confirmation": bool(missing),
        "next_steps": [
            "User OK workdir: plan_workdir(confirm_workdir=True)",
            "User OK pull: pull_container_images(confirm_workdir=True, confirm_pull=True)",
            "Then check_run_readiness → prepare_run → submit_job (ensure_image=True)",
        ],
        "env_hints": {
            "FOOTPRINT_MCP_CONTAINER_RUNTIME": "docker",
            "FOOTPRINT_MCP_SCHEDULER": "none (typical for local Docker)",
        },
        "config_fragment": "config/site/docker.example.yaml",
    }


def _image_keys_for_plan() -> list[str]:
    from .readiness import downstream_stages_for_plan

    plan = current_request_plan() or {}
    caller = plan.get("caller")
    if not caller:
        return []
    pp = plan_container_requirements(
        CFG,
        caller=str(caller),
        downstream=downstream_stages_for_plan(plan),
    )
    return [str(r.get("image_key")) for r in (pp.get("union_images") or []) if r.get("image_key")]


@mcp.tool()
def plan_setup_environment(probe_runtime: bool = True) -> dict[str, Any]:
    """Inventory environment setup for the confirmed plan (show user before mutating).

    Call this only after a plan is confirmed and the caller is already named.
    Do not invent a caller in order to plan the environment. This does not
    install or pull images. Lists container images, workspace paths, and
    orchestrated tools. Does not download.
    Writes a snapshot to ``{runs_root}/_setup/setup_summary.json`` when workdir is set.

    When ``probe_runtime`` is true (default), also attaches the Apptainer or Docker
    checklist formerly returned by ``plan_apptainer_environment`` /
    ``plan_docker_environment`` under ``runtime_environment``.
    """
    blocked = _setup_gate("plan_setup_environment")
    if blocked:
        return blocked
    plan, err = require_confirmed_plan()
    if err:
        return err
    assert plan is not None
    inv = build_setup_inventory(CFG, plan)
    inv["needs_confirmation"] = True
    inv["confirmed"] = False
    if probe_runtime:
        runtime = CFG.execution.container_runtime
        if runtime == "docker":
            inv["runtime_environment"] = plan_docker_environment(probe=True)
        elif runtime == "apptainer":
            inv["runtime_environment"] = plan_apptainer_environment(probe=True)
        else:
            inv["runtime_environment"] = {
                "ok": True,
                "container_runtime": runtime,
                "note": (
                    "An omitted runtime does not select Apptainer or Docker. "
                    "Set execution.container_runtime before pulling images."
                ),
            }
    sequence = inv.get("sequence") if isinstance(inv.get("sequence"), dict) else {}
    inv["next"] = (
        "Show the user sequence.order: what is needed, what is present, what is missing, how to get it, and the total time. "
        "Each missing item uses its own size and URL. Configure only after the user confirms. "
        "After setup, check again with sequence.recheck and change only the original step. "
        f"Total {sequence.get('total_hours')} hours, queue time excluded."
    )
    summary_path = setup_summary_path(CFG)
    if summary_path:
        ex = _executor()
        ex.mkdirs(summary_path.rsplit("/", 1)[0])
        ex.write_file(
            summary_path,
            json.dumps({"plan": plan, **inv}, indent=2, ensure_ascii=False) + "\n",
        )
        inv["summary_path"] = summary_path
    from .request_plan import reconcile_step_estimates
    from .setup_progress import build_setup_bars, planned_setup_doc

    plan = reconcile_step_estimates(plan)
    doc = planned_setup_doc(inv.get("orchestrated_tools") or [])
    stored_for_bars = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    locked_for_bars = stored_for_bars.get("locked_steps") if isinstance(stored_for_bars, dict) else None
    if isinstance(locked_for_bars, list):
        doc["locked_steps"] = [
            row for row in locked_for_bars
            if isinstance(row, dict) and row.get("kind") == "setup"
        ]
    inv["bars"] = build_setup_bars(doc)
    from .setup_progress import read_setup_progress

    live = read_setup_progress(CFG, _executor())
    live_doc = live.get("progress") if isinstance(live.get("progress"), dict) else {}
    live_status = str(live_doc.get("status") or "")
    if live.get("progress_present") and live_status in {"in_progress", "done", "failed"}:
        inv["needs_confirmation"] = False
        inv["confirmed"] = live_status != "failed"
        inv["setup_status"] = live_status
        if isinstance(live.get("bars"), dict):
            inv["bars"] = live["bars"]
        if live_status == "in_progress":
            inv["next"] = (
                "Setup is already running on the execution host. "
                "Show these bars. Do not say setup is at 0% or still waiting for confirmation. "
                "Do not start a second setup. The confirmed plan continues after the current step."
            )
        elif live_status == "done":
            inv["next"] = (
                "Environment setup finished. The confirmed plan continues with the remaining phases. "
                "Do not ask for setup confirmation again."
            )
        else:
            from .setup_progress import stopped_setup_note

            inv["next"] = (
                f"{stopped_setup_note(live_doc)} "
                "Report that step, including the exit code and the pull log when the pull itself failed."
            )
    from .estimate_table import attach_estimate_table
    from .step_eta import planned_setup_estimate

    stored = plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {}
    locked = stored.get("locked_steps") if isinstance(stored, dict) else None
    setup_probed = None
    if isinstance(locked, list) and locked:
        setup_rows = [row for row in locked if isinstance(row, dict) and row.get("kind") == "setup"]
        setup_probed = {
            "steps": setup_rows,
            "total_hours": stored.get("setup_hours"),
            "remaining_hours": stored.get("setup_hours"),
            "text": str(stored.get("text") or ""),
            "reused_plan": True,
        }
        inv["step_estimates"] = stored
    if setup_probed is None:
        setup_probed = planned_setup_estimate()
    if setup_probed is None:
        setup_probed = {
            "steps": [],
            "reused_plan": False,
            "text": "no setup estimate was recorded on the plan",
        }
    inv["setup_eta_probed"] = setup_probed
    return attach_estimate_table(inv, setup_probed=setup_probed)


@mcp.tool()
def setup_health() -> dict[str, Any]:
    """Progress of environment setup, with the Overall progress bar covering the confirmed plan.

    The Overall progress bar is the full plan (setup through report) once ``plan_request``
    has a goal or stage list. The current-step bar stays on the setup step that
    is running. An unfinished demo download keeps the package overall from
    ``demo_download_health``, including bytes already unpacked. A setup progress
    file does not replace that overall with a 0% plan bar. The plan bar returns
    when another setup step is running, or when every package is unpacked.
    ``bars.text`` is the English log; write it in the user's language.
    Setup and download lines keep a remaining time. Downloads use recorded
    archive sizes. Each needed download is probed on its own. Confirm-only
    tools use a short prior.
    """
    from .execution_session import restore_execution_session

    restore_execution_session(CFG)
    out = read_setup_progress(CFG, _executor())
    status = str((out.get("progress") or {}).get("status") or "")
    if status == "in_progress":
        from .confirmed_run import continuation_running
        from .setup_progress import setup_running_note

        out["started"] = True
        out["in_progress"] = True
        if continuation_running():
            out["note"] = (
                "This confirmed run is still going and continues until it errors or the report finishes. "
                "The progress below is current. Do not start another run."
            )
        else:
            out["note"] = setup_running_note(out.get("progress") or {})
    elif status == "failed":
        progress = out.get("progress") or {}
        out["in_progress"] = False
        from .setup_progress import stopped_setup_note

        out["note"] = stopped_setup_note(progress)
    elif out.get("planned_only"):
        out["note"] = (
            "Showing planned setup bars from setup_summary.json — "
            "run run_setup_environment(confirm_setup=True) to start."
        )
    elif not out.get("progress_present"):
        conf = {}
        progress = out.get("progress") if isinstance(out.get("progress"), dict) else {}
        if isinstance(progress.get("confirmations"), dict):
            conf = progress["confirmations"]
        if conf.get("workdir") or conf.get("workspace_create"):
            out["note"] = (
                "The work directory is confirmed in the setup progress. "
                "Environment setup has not started."
            )
        else:
            out["note"] = (
                "No setup_progress.json yet — call plan_setup_environment, then "
                "run_setup_environment after user confirmation."
            )
    from .workflow_progress import load_plan_for_workflow, present_full_bars

    segment = out.get("bars") if isinstance(out.get("bars"), dict) else {}
    full = present_full_bars(
        plan=load_plan_for_workflow(CFG, _executor()),
        setup_doc=out.get("progress") if isinstance(out.get("progress"), dict) else {},
        setup_bars=segment,
    )
    if full:
        out["segment_bars"] = segment
        out["bars"] = full
    from .progress_driver import annotate_progress_state, progress_job_sentence, read_progress_state

    driver_state = annotate_progress_state(
        CFG, read_progress_state(_executor(), str(CFG.runs_root or "")),
    )
    if driver_state:
        out["progress_driver"] = driver_state
        if isinstance(out.get("progress"), dict):
            out["progress"]["driver"] = driver_state
        prior = str(out.get("note") or "").strip()
        job_id = str(driver_state.get("driver_job_id") or driver_state.get("job_id") or "")
        if status in {"in_progress", "failed"} and job_id:
            sentence = f"Slurm job {job_id} is in this same progress record."
        elif status == "done":
            sentence = progress_job_sentence(driver_state)
        elif job_id:
            sentence = f"Slurm job {job_id} is in this same progress record."
        else:
            sentence = ""
        if sentence:
            out["note"] = (
                f"{prior} {sentence} "
                "Query this tool or workflow_health again; the connection does not have to stay open."
            ).strip()
    text = str((out.get("bars") or {}).get("text") or "").strip()
    if text:
        base = str(out.get("note") or "Environment setup progress.").rstrip()
        out["summary"] = f"{base}\n{text}"
    from .demo_packages import overlay_demo_download

    overlay_demo_download(out, setup_started=bool(out.get("progress_present")))
    return out


@mcp.tool()
def workflow_health(
    job_id: str | None = None,
    run_dir: str | None = None,
    prep_run_dir: str | None = None,
) -> dict[str, Any]:
    """Full-task progress: one Overall progress bar, current macro phase, and per-phase ETA.

    Phases follow the confirmed ``plan_request`` / ``plan`` goal: Setup →
    Preprocess (benchmark template) → Calling → Motif annotation → Footprint evaluate →
    Genetic enrichment → Figures → Report. Each phase lists inner steps and
    remaining time when checkpoints exist (``setup_progress``,
    ``preprocess_health``, ``job_health`` checkpoints, ``figure_delivery``).

    Write the bars for the user in the user's language. ``bars.text`` is the English log.
    Keep two bars: the current step, then the Overall progress bar for the confirmed plan.
    While a demo package is still unfinished and no later setup step is running,
    those bars are the package download. The overall is the sum of the package
    sizes and keeps bytes already unpacked. It is not replaced by a 0% plan bar.
    Do not collapse them into one percentage, and do not draw a second Overall progress
    bar that covers only setup or only the Slurm job. One check. Do not poll
    unless the user asks. While ``in_progress`` is true, do not start another
    progress job and do not call ``run_setup_environment`` again to advance a phase.

    Args:
        job_id: SLURM id or PID after ``submit_job``.
        run_dir: run directory for pipeline progress and report/figure status.
        prep_run_dir: preprocess run dir; inferred from plan when omitted.
    """
    from .execution_session import restore_execution_session

    restore_execution_session(CFG)
    ex = _executor()
    try:
        from .progress_driver import ingest_remote_journal

        ingest_remote_journal(CFG, ex)
    except Exception:
        pass
    plan = load_plan_for_workflow(CFG, ex)

    setup_out = read_setup_progress(CFG, ex)
    setup_bars = (setup_out.get("bars") or {}) if setup_out.get("ok") else {}
    setup_doc = setup_out.get("progress") or {}

    preprocess_out: dict[str, Any] | None = None
    preprocess_doc: dict[str, Any] | None = None
    preprocess_bars: dict[str, Any] | None = None
    scope_prep = str(plan.get("data_source") or "") == "benchmark_template"
    prep_path = str(prep_run_dir or "").strip().rstrip("/")
    if not prep_path and scope_prep:
        ds = str(plan.get("benchmark_dataset") or plan.get("dataset") or "").strip()
        if ds:
            prep_path = _run_dir(f"prep_{ds}")
    if scope_prep and prep_path and is_safe_path(prep_path):
        exists_map = _exec_exists_map(collect_probe_paths(CFG))
        preprocess_out = assess_preprocess_health(CFG, ex, prep_path, exists_map=exists_map)
        if preprocess_out.get("ok"):
            preprocess_doc = preprocess_out.get("progress")
            preprocess_bars = preprocess_out.get("bars")

    job_bars: dict[str, Any] | None = None
    job_state: str | None = None
    job_payload: dict[str, Any] | None = None
    health_progress: dict[str, Any] = {}
    from .progress_driver import annotate_progress_state, read_progress_state

    driver_state = annotate_progress_state(
        CFG, read_progress_state(ex, str(CFG.runs_root or "")),
    )
    jid = str(job_id or "").strip() or str(driver_state.get("job_id") or "")
    if jid:
        status = job_status(jid, run_dir=run_dir)
        if not status.get("ok"):
            return {
                "ok": False,
                "error": status.get("error") or "job_status failed",
                "setup": setup_out,
                "plan": {"goal": plan.get("goal"), "stages": plan.get("stages")},
            }
        run_dir = status.get("run_dir") or run_dir
        log_tail = ""
        log_complete = False
        if run_dir and is_safe_path(run_dir):
            from .job_health import read_job_log

            log_tail, log_complete = read_job_log(
                ex, run_dir, str(status.get("state") or ""),
            )
        files: dict[str, str] = {}
        if run_dir and is_safe_path(run_dir):
            files = collect_progress_files(ex, run_dir.rstrip("/"), PROGRESS_FILES)
        progress = read_step_progress(files)
        from .job_health import parse_elapsed_hours

        if not progress.get("elapsed_hours"):
            elapsed_hours = parse_elapsed_hours(status.get("elapsed"))
            if elapsed_hours:
                progress["elapsed_hours"] = elapsed_hours
        health = assess_job_health(status, log_tail, progress)
        job_bars = health.get("bars")
        job_state = str(status.get("state") or "")
        job_payload = {
            "job_id": jid,
            "run_dir": run_dir,
            "state": job_state,
            "log_tail": log_tail,
            "log_complete": log_complete,
            **{k: health[k] for k in ("healthy", "alive", "summary") if k in health},
        }
        health_progress = progress if isinstance(progress, dict) else {}

    report_run = run_dir.rstrip("/") if run_dir and is_safe_path(run_dir) else ""
    if str((driver_state or {}).get("step") or "") == "report":
        from .progress_driver import publish_driver_report

        published = publish_driver_report(CFG, ex)
        if not report_run:
            for directory in published.get("report_dirs") or []:
                if directory and is_safe_path(str(directory)):
                    report_run = str(directory)
                    break
    fig_snap, rep_snap = _figure_report_snapshot(ex, report_run or None)
    from .workflow_progress import attach_job_stage

    plan = attach_job_stage(plan, health_progress)

    bars = build_workflow_bars(
        plan=plan,
        setup_doc=setup_doc,
        setup_bars=setup_bars,
        preprocess_doc=preprocess_doc,
        preprocess_bars=preprocess_bars,
        job_bars=job_bars if isinstance(job_bars, dict) else None,
        job_state=job_state,
        job_id=jid or None,
        job_stage=str(health_progress.get("stage") or "") or None,
        job_elapsed_hours=health_progress.get("elapsed_hours"),
        run_dir=report_run or run_dir,
        figure_snap=fig_snap,
        report_snap=rep_snap,
    )
    out: dict[str, Any] = {
        "ok": True,
        "bars": bars,
        "plan": {
            "goal": plan.get("goal"),
            "stages": plan.get("stages"),
            "phase_order": bars.get("phase_order"),
        },
        "setup": setup_out,
        "preprocess": preprocess_out,
        "macro_phase": bars.get("macro_phase"),
        "job": job_payload,
        "progress_driver": driver_state or None,
    }
    text = str(bars.get("text") or "").strip()
    from .estimate_table import build_estimate_table

    setup_probed = (setup_out.get("bars") or {}).get("setup_eta")
    if not isinstance(setup_probed, dict):
        setup_probed = None
    from .request_plan import reconcile_step_estimates

    plan = reconcile_step_estimates(plan)
    est_table = build_estimate_table(
        plan.get("step_estimates") if isinstance(plan.get("step_estimates"), dict) else {},
        setup_probed=setup_probed,
    )
    out["estimate_table"] = est_table
    if text:
        block = est_table.get("markdown_table") if isinstance(est_table, dict) else ""
        out["summary"] = "Whole-task progress (weighted by plan phase)\n" + text
        if block:
            out["summary"] += "\n\nEstimate table (sign-off is the first row)\n" + str(block)
    from .demo_packages import overlay_demo_download

    overlay_demo_download(out, setup_started=bool(setup_out.get("progress_present")))
    return out


def _point_at_demo_genome(plan: dict[str, Any] | None = None) -> bool:
    """Use the demo chr19 genome and its 12-motif MEME.

    A demo plan selects that package in its defaults, including before the
    archive is unpacked. Otherwise switch only when the files are already
    on the execution host.
    """
    from .demo_packages import (
        apply_demo_reference_defaults,
        apply_unpacked_demo_reference,
        plan_uses_demo_reference,
        unpacked_demo_reference,
    )

    if plan_uses_demo_reference(plan):
        return apply_demo_reference_defaults(CFG)
    paths = unpacked_demo_reference(str(CFG.runs_root or ""))
    if not paths["genome_fasta"].startswith("/"):
        return False
    try:
        found = _executor().paths_exist(list(paths.values()), timeout=60)
    except Exception:
        return False
    return apply_unpacked_demo_reference(CFG, found)


_DECLARED_DEMO_ARGS = {
    "bam": "bam",
    "peaks": "peaks",
    "fragments": "fragments",
    "motif_db": "motif_db",
    "tf_list": "tf_list",
    "cell_line": "cell_line",
    "chroms": "chroms",
    "pre_shifted": "pre_shifted",
    "peaks_source": "peaks_source",
    "assay": "assay",
    "genome": "genome",
    "ref_fasta": "genome_fasta",
    "max_motifs": "max_motifs",
    "n_reads": "n_reads",
    "n_fragments": "n_fragments",
    "n_barcodes": "n_barcodes",
}


def _with_declared_demo(plan: dict[str, Any] | None = None, **values: Any) -> dict[str, Any]:
    """Fill omitted tool arguments from the demo plan's declared inputs."""
    from .demo_packages import declared_demo_inputs

    declared = declared_demo_inputs(plan)
    if not declared:
        return values
    out = dict(values)
    for arg, key in _DECLARED_DEMO_ARGS.items():
        if arg not in out or out[arg] not in (None, ""):
            continue
        incoming = declared.get(key)
        if incoming in (None, ""):
            continue
        if arg == "max_motifs":
            try:
                incoming = int(incoming)
            except (TypeError, ValueError):
                continue
        out[arg] = incoming
    return out


def _demo_fragments(plan: dict[str, Any]) -> str | None:
    scenario = str(plan.get("demo_scenario") or "")
    if scenario not in {"scatac", "bmmc"}:
        return None
    from .demo_packages import scenario_defaults

    defaults = scenario_defaults(scenario)
    text = str((defaults or {}).get("fragments") or "").strip()
    return text or None


def _setup_peakseq_readlen(plan: dict[str, Any]) -> int:
    """PeakSeq merlen from the plan, or from the BAM on the execution host."""
    params = plan.get("parameters") if isinstance(plan.get("parameters"), dict) else {}
    inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    paths = inputs.get("paths") if isinstance(inputs.get("paths"), dict) else {}
    for raw in (params.get("readlen"), inputs.get("readlen"), plan.get("readlen")):
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    bam = str(paths.get("bam") or params.get("bam") or (plan.get("direct_inputs") or {}).get("bam") or "")
    if bam.startswith("/"):
        inferred = _infer_bam_readlen(bam)
        if inferred:
            return inferred
    return 36


def _infer_bam_readlen(bam: str) -> int | None:
    """Modal mapped read length from a BAM on the execution host."""
    import shlex

    script = (
        "python3 - <<'PY'\n"
        "import gzip, struct, collections\n"
        f"path = {bam!r}\n"
        "raw = open(path, 'rb').read(2)\n"
        "fh = gzip.open(path, 'rb') if raw == b'\\x1f\\x8b' else open(path, 'rb')\n"
        "magic = fh.read(4)\n"
        "if magic != b'BAM\\x01':\n"
        "    raise SystemExit\n"
        "hlen = struct.unpack('<i', fh.read(4))[0]\n"
        "fh.read(hlen)\n"
        "nref = struct.unpack('<i', fh.read(4))[0]\n"
        "for _ in range(nref):\n"
        "    nlen = struct.unpack('<i', fh.read(4))[0]\n"
        "    fh.read(nlen + 4)\n"
        "counts = collections.Counter()\n"
        "seen = 0\n"
        "while seen < 20000:\n"
        "    block = fh.read(4)\n"
        "    if len(block) < 4:\n"
        "        break\n"
        "    size = struct.unpack('<i', block)[0]\n"
        "    data = fh.read(size)\n"
        "    if len(data) < 32:\n"
        "        break\n"
        "    l_seq = struct.unpack('<i', data[16:20])[0]\n"
        "    flag = struct.unpack('<H', data[12:14])[0]\n"
        "    if l_seq > 0 and not (flag & 0x4):\n"
        "        counts[l_seq] += 1\n"
        "        seen += 1\n"
        "print(counts.most_common(1)[0][0] if counts else '')\n"
        "PY"
    )
    try:
        result = _executor().run(script, timeout=120, effect=False)
    except Exception:
        return None
    text = str(getattr(result, "stdout", "") or "").strip().splitlines()
    if not text:
        return None
    try:
        value = int(text[-1])
    except ValueError:
        return None
    return value if value > 0 else None


def _setup_phase_readiness(plan: dict[str, Any], caller: str | None) -> dict[str, Any]:
    """Readiness during env setup: record gaps, then let later steps fill them."""
    from .readiness import downstream_stages_for_plan, setup_gaps_follow_later_steps

    if not caller:
        return {"ok": True, "skipped": True}
    demo_genome = _point_at_demo_genome(plan)
    fragments = _demo_fragments(plan)
    declared = _with_declared_demo(
        plan,
        bam=None,
        peaks=None,
        motif_db=None,
        fragments=fragments,
    )
    out = check_run_readiness(
        caller=str(caller),
        genome=str(plan.get("genome") or "") or None,
        assay=str(plan.get("assay") or "") or None,
        bam=declared.get("bam"),
        peaks=declared.get("peaks"),
        motif_db=declared.get("motif_db"),
        fragments=declared.get("fragments"),
        downstream=downstream_stages_for_plan(plan),
        probe=True,
    )
    if out.get("ok"):
        return out
    if not setup_gaps_follow_later_steps(out):
        return out
    assay = str(plan.get("assay") or "").lower()
    notes = ["setup: missing references and images are filled by later steps; this step does not finish setup"]
    if "scatac" in assay or "single" in assay:
        notes.append(
            "scATAC fragments are converted to a pseudo-bulk BAM by run_scatac_pseudobulk, "
            "and peaks are called again with MACS2. Setup does not require a ready BAM or peaks"
        )
    if demo_genome:
        notes.append("the chr19 reference uses the unpacked mini_reference; the full hg38.fa is not checked")
    stages = plan.get("stages") if isinstance(plan.get("stages"), list) else []
    if "evaluate" not in stages and "mpbs_peak" not in stages:
        notes.append("this plan has no evaluate or mpbs_peak, so mltools is not required")
    return {
        **out,
        "ok": True,
        "setup_soft_pass": True,
        "note": "。".join(notes),
    }


_DEMO_GENOME_ASSETS = frozenset({
    "genome_fasta", "chrom_sizes", "motif_db", "motif_db_meme",
})


def _demo_has_mini_reference() -> bool:
    try:
        from .demo_packages import active_demo_compute, package_status, resolve_demo_root
    except Exception:
        return False
    demo = active_demo_compute()
    if not isinstance(demo, dict) or "mini_reference" not in (demo.get("packages") or []):
        return False
    try:
        rows = package_status(resolve_demo_root()).get("packages") or []
    except Exception:
        return False
    return any(
        isinstance(row, dict) and row.get("package") == "mini_reference" and row.get("ready")
        for row in rows
    )


def _setup_reference_names(plan: dict[str, Any], caller: str | None) -> list[str]:
    """Managed reference keys this caller still needs. Demo chr19 skips full hg38."""
    if not caller:
        return []
    probed = check_run_readiness(
        caller=str(caller),
        genome=str(plan.get("genome") or "") or None,
        assay=str(plan.get("assay") or "") or None,
        probe=True,
    )
    names: list[str] = []
    for step in probed.get("next_steps") or []:
        if not isinstance(step, dict) or step.get("tool") != "ensure_references":
            continue
        for name in step.get("names") or []:
            text = str(name)
            if text and text not in names:
                names.append(text)
    from .demo_packages import plan_uses_demo_reference

    if (
        plan_uses_demo_reference(plan)
        or _demo_has_mini_reference()
        or _demo_genome_files_present()
    ):
        names = [name for name in names if name not in _DEMO_GENOME_ASSETS]
    return names


def _setup_ensure_hint_rgtdata(plan: dict[str, Any]) -> dict[str, Any]:
    """Record RGT-HINT rgtdata using the genome the confirmed plan already named.

    An omitted or unconfirmed build is not filled from the site config.
    ``fetch_genome`` stays on. The bootstrap script leaves an existing
    ``genome_<build>.fa`` in place and does not download it again.
    """
    from .genome_refs import explicit_genome_build, genome_clarification_needed

    organism = explicit_genome_build(str(plan.get("genome") or ""))
    if str(plan.get("genome_status") or "") != "confirmed" or not organism:
        return genome_clarification_needed()
    return ensure_hint_rgtdata(
        out_name="setup_hint_rgtdata", organism=organism, submit=True,
    )


def _demo_genome_files_present() -> bool:
    """True when the demo chr19 genome is already unpacked on the execution host.

    Package ready flags can stay false when the readiness probe fails. The files
    still replace a full hg38 download.
    """
    root = str(CFG.runs_root or "").rstrip("/")
    if not root.startswith("/"):
        return False
    genome = f"{root}/demo/reference/genome.fa"
    sizes = f"{root}/demo/reference/genome.sizes"
    try:
        found = _executor().paths_exist([genome, sizes], timeout=60)
    except Exception:
        return False
    return bool(found.get(genome) and found.get(sizes))


@mcp.tool()
@auxiliary_tool("setup")
def run_setup_environment(
    confirm_setup: bool = False,
    confirm_workdir: bool = False,
    confirm_create_dirs: bool = False,
    confirm_pull: bool = False,
    confirm_download: bool = False,
    skip_workdir_check: bool = False,
    benchmark_dataset: str | None = None,
) -> dict[str, Any]:
    """Run orchestrated environment setup for the confirmed plan (checkpoint + progress).

    Requires ``confirm_setup`` after ``plan_setup_environment``. Also passes through
    ``confirm_pull`` / ``confirm_download`` for large container/reference downloads.
    A confirmed setup runs without a process-wide submit switch.

    After the plan is confirmed, this call is the environment setup that
    performs the full image pull through ``pull_container_images``. It does
    not run the timing probe. Read ``footprint://guide/image-pull-timing``
    before this call when that index route matches.
    """
    from .operation_auth import effect_refused

    if confirm_setup or confirm_pull or confirm_download:
        blocked_effect = effect_refused("run_setup_environment")
        if blocked_effect:
            return blocked_effect
    from .execution_session import restore_execution_session

    restore_execution_session(CFG)
    from .execution_session import persist_active_execution

    persist_active_execution(CFG)
    blocked = _setup_gate("run_setup_environment")
    if blocked:
        return blocked
    plan, err = require_confirmed_plan()
    if err:
        return err
    assert plan is not None
    wd = _workdir_gate(
        CFG, confirm=confirm_workdir, skip=skip_workdir_check,
        stage="run_setup_environment",
    )
    if wd:
        return wd
    if not confirmation_satisfied("setup", confirm_setup):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "environment setup not confirmed",
            "next": "plan_setup_environment → user OK → confirm_setup=True.",
        }
    ex = _executor()
    writer = SetupProgressWriter(CFG, ex)
    caller = plan.get("caller")
    if caller:
        from .method_identity import canonical_method_id

        caller = canonical_method_id(str(caller).strip()) or str(caller).strip()
    runtime = CFG.execution.container_runtime

    def _keys() -> list[str]:
        return _image_keys_for_plan()

    ref_names = _setup_reference_names(plan, str(caller) if caller else None)

    def _setup_runtime_probe() -> dict[str, Any]:
        # Formal step name is plan_setup_environment; helpers stay internal.
        if runtime == "docker":
            return plan_docker_environment(probe=True)
        if runtime == "apptainer":
            return plan_apptainer_environment(probe=True)
        return {
            "ok": True,
            "container_runtime": runtime,
            "note": (
                "An omitted runtime does not select Apptainer or Docker. "
                "Set execution.container_runtime before pulling images."
            ),
        }

    handlers: dict[str, Any] = {
        "plan_setup_environment": _setup_runtime_probe,
        "install_remote_apptainer": lambda: _install_apptainer_if_needed(),
        "prepare_demo": lambda: _setup_prepare_demo(plan),
        "fetch_benchmark_data": lambda: _setup_fetch_benchmark(benchmark_dataset, confirm_workdir),
        "check_run_readiness": lambda: _setup_phase_readiness(plan, caller),
        "ensure_references": lambda: (
            ensure_references(names=ref_names)
            if ref_names
            else {"ok": True, "skipped": True, "note": "this path has no more hosted references to download"}
        ),
        "ensure_hint_rgtdata": lambda: (
            _setup_ensure_hint_rgtdata(plan) if caller == "HINT"
            else {"ok": True, "skipped": True}
        ),
        "bootstrap_scprinter_offline_cache": lambda: bootstrap_scprinter_offline_cache(
            submit=True, ensure_image=True)
        if caller and str(caller).startswith("scPrinter") else {"ok": True, "skipped": True},
        "ensure_scprinter_cache": lambda: ensure_scprinter_cache(submit=True)
        if caller and str(caller).startswith("scPrinter") else {"ok": True, "skipped": True},
        "build_peakseq_mapdir": lambda: build_peakseq_mapdir(
            readlen=_setup_peakseq_readlen(plan), out_name="setup_peakseq", submit=True)
        if caller == "DNase2TF" else {"ok": True, "skipped": True},
        "ensure_fimo": lambda: ensure_fimo(out_name="setup_fimo", submit=True),
        "ensure_cell_tf_list": lambda: ensure_cell_tf_list(
            cell_line="K562", out_name="setup_cell_tf_list", submit=True),
        "plan_fimo_cache_staging": lambda: plan_fimo_cache_staging(),
        "stage_benchmark_fimo_cache": lambda: stage_benchmark_fimo_cache(
            confirm_workdir=True, confirm_download=confirm_download, skip_workdir_check=True)
        if confirm_download else {"ok": True, "skipped": True, "note": "confirm_download=False"},
        "plan_evaluate_ground_truth": lambda: plan_evaluate_ground_truth(cell_line="K562"),
        "stage_benchmark_reference_set": lambda: stage_benchmark_reference_set(
            confirm_workdir=True, confirm_download=confirm_download, skip_workdir_check=True)
        if confirm_download else {"ok": True, "skipped": True, "note": "confirm_download=False"},
        "import_evaluate_reference_set_cache": lambda: import_evaluate_reference_set_cache(
            cell_line="K562", confirm_workdir=True, confirm_import=confirm_download,
            skip_workdir_check=True),
        "plan_chip_union_staging": lambda: plan_chip_union_staging(),
        "stage_benchmark_chip_unions": lambda: stage_benchmark_chip_unions(
            confirm_workdir=True, confirm_download=confirm_download, skip_workdir_check=True)
        if confirm_download else {"ok": True, "skipped": True, "note": "confirm_download=False"},
        "import_chip_union_beds": lambda: import_chip_union_beds(
            confirm_workdir=True, confirm_import=confirm_download, skip_workdir_check=True),
        "pull_container_images": lambda: _setup_pull_images(
            confirm_pull, writer, confirm_create_dirs=confirm_create_dirs,
        ),
        "sync_drivers": lambda: sync_drivers(),
    }
    out = run_orchestrated_setup(CFG, plan, handlers=handlers, writer=writer)
    if confirm_setup and (out.get("in_progress") or out.get("complete")):
        from .confirmed_run import remember_confirmed_run, schedule_confirmed_run

        remember_confirmed_run(CFG, plan)
        schedule_confirmed_run(CFG)
        out["continued"] = True
        from .confirmed_run import _read_record

        record = _read_record(CFG)
        job_id = str(record.get("driver_job_id") or "")
        if job_id:
            out["progress_driver"] = {
                "job_id": job_id,
                "scheduler": "slurm",
                "partition": record.get("partition") or CFG.execution.slurm.partition,
            }
            order = str(out.get("plan_order") or "")
            out["next"] = (
                f"Slurm job {job_id} is advancing the confirmed plan"
                f"{(' in this order: ' + order) if order else ''}. "
                "MCP does not need to stay connected. "
                "Do not start a second setup or a second progress job."
            )
    return out


def _setup_prepare_demo(plan: dict[str, Any]) -> dict[str, Any]:
    """Install the confirmed demo scenario. A different scenario is not this plan."""
    scenario = str(plan.get("demo_scenario") or "")
    if not scenario:
        return {"ok": True, "skipped": True, "note": "this plan is not a demo scenario"}
    from .demo_packages import prepare_demo as _prepare_demo

    out = _prepare_demo(scenario)
    if out.get("ok"):
        names = "、".join(str(name) for name in (plan.get("demo_packages") or []))
        out["summary"] = f"demo {scenario} installed: {names}"
        return out
    failed = next(
        (row for row in reversed(out.get("stages") or []) if not row.get("ok")),
        {},
    )
    out["error"] = str(out.get("error") or failed.get("error") or "prepare_demo failed")
    if failed.get("package"):
        out["package"] = failed["package"]
    return out


def _install_apptainer_if_needed() -> dict[str, Any]:
    probe = plan_apptainer_environment(probe=True)
    if probe.get("needs_input"):
        return {
            "ok": False,
            "failed": False,
            "executed": False,
            "needs_input": probe.get("needs_input"),
            "ask": probe.get("ask"),
            "probe": probe,
        }
    if not probe.get("probed"):
        return {
            "ok": False,
            "error": str(probe.get("error") or "could not probe apptainer on the execution host"),
            "probe": probe,
        }
    if probe.get("present") and probe.get("on_path"):
        return {"ok": True, "skipped": True, "summary": "apptainer on PATH", "probe": probe}
    if probe.get("needs_install"):
        return install_remote_apptainer()
    return {
        "ok": True,
        "skipped": True,
        "summary": "apptainer is present; not reinstalling",
        "probe": probe,
    }


def _setup_fetch_benchmark(dataset: str | None, confirm_workdir: bool) -> dict[str, Any]:
    plan = current_request_plan() or {}
    if plan.get("data_source") != "benchmark_template":
        return {"ok": True, "skipped": True, "note": "not benchmark_template"}
    ds = dataset or plan.get("benchmark_dataset")
    if not ds:
        return {
            "ok": False,
            "error": "benchmark_template needs benchmark_dataset= or a dataset in the plan",
        }
    return fetch_benchmark_data(
        dataset=str(ds), confirm_workdir=confirm_workdir, skip_workdir_check=True,
    )


def _setup_pull_images(
    confirm_pull: bool,
    writer: SetupProgressWriter,
    *,
    confirm_create_dirs: bool = False,
) -> dict[str, Any]:
    return _pull_container_images_body(
        confirm_workdir=True,
        confirm_create_dirs=confirm_create_dirs,
        skip_workdir_check=True,
        confirm_pull=confirm_pull,
        only_missing=True,
        track_progress=writer,
    )


def resolve_container_pull_targets(
    image_keys: list[str] | None = None,
    caller: str | None = None,
    downstream: list[str] | None = None,
    prep: list[str] | None = None,
    reference: list[str] | None = None,
    include_all_callers: bool = False,
) -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``plan_container_images(resolve_targets=True)``."""
    return plan_container_images(
        caller=caller,
        downstream=downstream,
        prep=prep,
        reference=reference,
        include_all_callers=include_all_callers,
        resolve_targets=True,
        image_keys=image_keys,
    )


def pull_container_image_keys(
    image_keys: list[str],
    only_missing: bool = True,
    confirm_workdir: bool = False,
    confirm_create_dirs: bool = False,
    confirm_pull: bool = False,
    skip_workdir_check: bool = False,
) -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``pull_container_images(names=...)``."""
    return _pull_container_images_body(
        names=image_keys,
        only_missing=only_missing,
        confirm_workdir=confirm_workdir,
        confirm_create_dirs=confirm_create_dirs,
        confirm_pull=confirm_pull,
        skip_workdir_check=skip_workdir_check,
    )


def pull_images_for_caller(
    caller: str,
    downstream: list[str] | None = None,
    prep: list[str] | None = None,
    reference: list[str] | None = None,
    only_missing: bool = True,
    confirm_workdir: bool = False,
    confirm_create_dirs: bool = False,
    confirm_pull: bool = False,
    skip_workdir_check: bool = False,
) -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``pull_container_images(caller=...)``."""
    return _pull_container_images_body(
        caller=caller,
        downstream=downstream,
        prep=prep,
        reference=reference,
        only_missing=only_missing,
        confirm_workdir=confirm_workdir,
        confirm_create_dirs=confirm_create_dirs,
        confirm_pull=confirm_pull,
        skip_workdir_check=skip_workdir_check,
    )


@mcp.tool()
@auxiliary_tool("setup")
def pull_container_images(
    names: list[str] | None = None,
    caller: str | None = None,
    downstream: list[str] | None = None,
    prep: list[str] | None = None,
    reference: list[str] | None = None,
    include_all_callers: bool = False,
    only_missing: bool = True,
    confirm_workdir: bool = False,
    confirm_create_dirs: bool = False,
    confirm_pull: bool = False,
    skip_workdir_check: bool = False,
) -> dict[str, Any]:
    """Pull container images on the execution host (docker or apptainer).

    Key selection (first match wins): ``names`` / ``image_keys`` → ``caller`` /
    ``include_all_callers`` → confirmed plan ``union_images``.

    Covers the former ``pull_images_for_caller`` and ``pull_container_image_keys``
    entry points via ``caller=`` and ``names=``.

    Pull refs use ``registry/images.yaml`` ``docker_url`` when set, else registry
    ``container.apptainer.pull``, with ``execution.docker_registry_mirror`` applied.
    Requires ``confirm_pull`` (docker) after ``plan_setup_environment`` / ``check_images``.
    ``confirm_pull`` false does not pull.

    This is the full image download. It runs after the user has confirmed the
    plan. The short timing pull inside ``plan_request`` does not leave a SIF
    and is not this call. Do not call this to estimate download time. Read
    ``footprint://guide/image-pull-timing`` before this call when that index
    route matches.
    """
    if confirm_pull:
        from .operation_auth import effect_refused

        blocked_effect = effect_refused("pull_container_images")
        if blocked_effect:
            return blocked_effect
    return _pull_container_images_body(
        names=names,
        caller=caller,
        downstream=downstream,
        prep=prep,
        reference=reference,
        include_all_callers=include_all_callers,
        only_missing=only_missing,
        confirm_workdir=confirm_workdir,
        confirm_create_dirs=confirm_create_dirs,
        confirm_pull=confirm_pull,
        skip_workdir_check=skip_workdir_check,
    )


def list_images(only_missing_links: bool = False) -> dict[str, Any]:
    """Compatibility helper (not MCP-registered). Prefer ``plan_container_images(include_manifest=True)``."""
    manifest = yaml.safe_load(CFG.images_manifest.read_text()) if CFG.images_manifest.is_file() else {}
    docker_hub = (manifest or {}).get("docker_hub") or {}
    pub_repos = set((docker_hub.get("published_repositories") or []))
    images = (manifest or {}).get("images", {})
    rows = []
    for name, info in images.items():
        has_link = bool(info.get("apptainer_url") or info.get("docker_url"))
        if only_missing_links and has_link:
            continue
        docker_ref = str(info.get("docker") or "")
        hub_repo = ""
        if "/" in docker_ref:
            hub_repo = docker_ref.split("/", 1)[1].split(":")[0]
        if "hub_published" in info:
            hub_pub = bool(info.get("hub_published"))
        else:
            hub_pub = (hub_repo in pub_repos) if hub_repo else True
        rows.append({"image": name, "sif": info.get("sif"), "docker": info.get("docker"),
                     "apptainer_url": info.get("apptainer_url", ""),
                     "docker_url": info.get("docker_url", ""),
                     "hub_repo": hub_repo,
                     "hub_published": hub_pub,
                     "has_download_link": has_link})
    return {"count": len(rows), "manifest": str(CFG.images_manifest),
            "docker_hub": docker_hub,
            "images": rows,
            "note": "Docker pulls: registry/images.yaml docker_url (yetifootprint org on Docker Hub)."}


def _reference_asset_key(config_key: str) -> str:
    """``references.genome_fasta`` → ``genome_fasta``; ``references.chip_bed.K562`` → ``chip_bed.K562``."""
    key = str(config_key or "").strip()
    if key.startswith("references."):
        key = key[len("references."):]
    return key


@mcp.tool()
def list_reference_staging(only_missing_links: bool = False) -> dict[str, Any]:
    """List reference assets, bundle layout, and HTTPS download links for bootstrap.

    Reads ``config/reference_bundle_manifest.yaml`` (``reference_bundle.manifest``).
    Merges live ``references.*.url`` from the loaded config when the manifest
    entry is still empty. Use ``only_missing_links=True`` to see what still
    needs a URL before ``ensure_references`` / ``install_reference_bundle`` on
    a fresh host.
    """
    path = CFG.reference_bundle_manifest
    manifest = yaml.safe_load(path.read_text()) if path.is_file() else {}
    monolith = dict((manifest or {}).get("monolith") or {})
    if not monolith.get("url"):
        monolith["url"] = CFG.reference_bundle.get("url", "")
    if not monolith.get("sha256"):
        monolith["sha256"] = CFG.reference_bundle.get("sha256", "")
    gt = dict((manifest or {}).get("optional_ground_truth_archive") or {})
    if not gt.get("url"):
        gt["url"] = str(CFG.benchmark_ground_truth.get("url") or "")
    if not gt.get("sha256"):
        gt["sha256"] = str(CFG.benchmark_ground_truth.get("sha256") or "")

    rows: list[dict[str, Any]] = []
    for item in (manifest or {}).get("components") or []:
        asset_key = _reference_asset_key(str(item.get("config_key") or ""))
        asset = CFG.reference_assets.get(asset_key) or {}
        url = str(item.get("url") or asset.get("url") or "").strip()
        sha = str(item.get("sha256") or asset.get("sha256") or "").strip()
        has_link = url.startswith("https://")
        obtain = item.get("obtain") or "ensure_references"
        needs_url = obtain in {"ensure_references", "manual"} and not has_link
        if only_missing_links and not needs_url and has_link:
            continue
        if only_missing_links and obtain not in {"ensure_references", "manual"} and has_link:
            continue
        row: dict[str, Any] = {
            "id": item.get("id"),
            "config_key": item.get("config_key"),
            "cache_relpath": item.get("cache_relpath", ""),
            "obtain": obtain,
            "url": url,
            "sha256": sha,
            "has_download_link": has_link,
            "needs_https_url": needs_url,
        }
        if item.get("auxiliary_urls"):
            row["auxiliary_urls"] = item["auxiliary_urls"]
        if item.get("notes"):
            row["notes"] = str(item["notes"]).strip().replace("\n", " ")
        rows.append(row)

    missing = sum(1 for r in rows if r.get("needs_https_url"))
    refset_cfg = dict(CFG.benchmark_reference_set or {})
    refset_manifest = dict((manifest or {}).get("benchmark_reference_set") or {})
    refset_archives: list[dict[str, Any]] = []
    for key, val in (refset_cfg.get("archives") or {}).items():
        if not isinstance(val, dict):
            continue
        url = str(val.get("url") or "").strip()
        refset_archives.append({
            "id": key,
            "file": val.get("file", ""),
            "url": url,
            "md5": val.get("md5", ""),
            "sha256": val.get("sha256", ""),
            "obtain": val.get("obtain", ""),
            "extract_to": val.get("extract_to", ""),
            "has_download_link": url.startswith("https://"),
        })
    benchmark_reference_set = {
        "doi": refset_cfg.get("doi") or refset_manifest.get("doi", ""),
        "source_zenodo": refset_cfg.get("source_zenodo") or refset_manifest.get("record_url", ""),
        "access": refset_cfg.get("access", ""),
        "zenodo_token_env": refset_cfg.get("zenodo_token_env")
        or refset_manifest.get("zenodo_token_env", ""),
        "staging_dir": refset_cfg.get("staging_dir", ""),
        "related_deposits": refset_cfg.get("related_deposits") or {},
        "archives": refset_archives,
        "access_note": str(refset_manifest.get("access_note") or "").strip().replace("\n", " "),
    }
    return {
        "manifest": str(path),
        "reference_cache_dir": CFG.reference_cache_dir,
        "monolith": monolith,
        "optional_ground_truth_archive": gt,
        "benchmark_reference_set": benchmark_reference_set,
        "recommended_bundle_layout": (manifest or {}).get("recommended_bundle_layout") or [],
        "external_staging": (manifest or {}).get("external_staging") or [],
        "count": len(rows),
        "missing_https_url_count": missing,
        "components": rows,
        "note": (
            "Fill empty url/sha256 in the manifest and/or config.yaml references.*, "
            "then ensure_references or install_reference_bundle on a networked node."
        ),
    }


def list_vuckovic_gwas_traits() -> dict[str, Any]:
    """Official Vuckovic 2020 GWAS download index (compatibility helper, not MCP-registered).

    Prefer ``plan_gwas_trait_scope()`` with no trait_ids/preset for the catalog.
    """
    path = CFG.gwas_vuckovic_manifest
    manifest = yaml.safe_load(path.read_text()) if path.is_file() else {}
    traits = list((manifest or {}).get("traits") or [])
    bundle = (CFG.benchmark_gwas.get("processed_sumstats_bundle") or {})
    return {
        "manifest": str(path),
        "discovery_n": (manifest or {}).get("discovery", {}).get("n")
        or CFG.benchmark_gwas.get("discovery_n"),
        "official_portals": (manifest or {}).get("official_portals") or {},
        "citation": (manifest or {}).get("citation") or {},
        "processed_sumstats_bundle": bundle,
        "count": len(traits),
        "traits": traits,
        "note": (
            "Download harmonised summary statistics from each study_url (GWAS Catalog). "
            "Pipeline expects munged files under gwas_trait_validation/sumstats/ — "
            "see benchmark/BM_sc_data/gwas_trait_validation/README.zh.md."
        ),
    }


@mcp.tool()
def plan_gwas_trait_scope(
    trait_ids: list[str] | None = None,
    preset: str | None = None,
    gwas_validation_root: str | None = None,
    confirm_trait_scope: bool = False,
) -> dict[str, Any]:
    """Plan Vuckovic blood-trait scope for LDSC / g-chromVAR (multi-trait enrichment).

    Pick traits explicitly with ``trait_ids`` or a preset:
    ``all20`` (full benchmark panel), ``pipeline_pilot`` (20 traits, pipeline order),
    ``quick4`` (mono, rbc, hgb, lym). Sumstats paths resolve under
    ``gwas_validation_root`` (config ``benchmark_gwas.gwas_validation_root`` or auto-detect).

    With neither ``trait_ids`` nor ``preset``, returns the official Vuckovic catalog
    (former ``list_vuckovic_gwas_traits``). After the user approves the table, call
    with ``confirm_trait_scope=True`` to write ``gwas_trait_ids`` onto the confirmed
    plan's user inputs.
    """
    from .confirmation_policy import confirmation_satisfied
    from .gwas_trait_scope import TRAIT_PRESETS, resolve_trait_scope
    from .request_plan import stamp_user_inputs

    if not trait_ids and not preset and not confirm_trait_scope:
        catalog = list_vuckovic_gwas_traits()
        return {
            "ok": True,
            "catalog_only": True,
            "presets": sorted({*TRAIT_PRESETS.keys(), "all20"}),
            "next": "Pick trait_ids=[...] or preset= (quick4, all20, pipeline_pilot), then confirm_trait_scope=True",
            **catalog,
        }

    try:
        scope = resolve_trait_scope(
            CFG,
            trait_ids=trait_ids,
            preset=preset,
            gwas_validation_root=gwas_validation_root,
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "presets": sorted({*TRAIT_PRESETS.keys(), "all20"})}

    if not scope.get("trait_ids"):
        return {
            "ok": False,
            "error": "provide trait_ids=[...] or preset= (e.g. quick4, all20, pipeline_pilot)",
            "presets": sorted({*TRAIT_PRESETS.keys(), "all20"}),
            "hint": "call plan_gwas_trait_scope() with no args for the full catalog",
            "catalog": list_vuckovic_gwas_traits(),
        }

    out: dict[str, Any] = {
        "ok": True,
        "preview": not confirm_trait_scope,
        **scope,
        "presets": sorted({*TRAIT_PRESETS.keys(), "all20"}),
        "next": (
            "After the user confirms the trait list, call plan_gwas_trait_scope(confirm_trait_scope=True, ...same arguments...)"
            if not confirm_trait_scope
            else "gwas_trait_ids are written to user_inputs; continue with plan_autonomous_workflow"
        ),
    }
    if confirm_trait_scope:
        if not confirmation_satisfied("trait_scope", confirm_trait_scope):
            return {
                "ok": False,
                "needs_confirmation": True,
                "error": "confirm the trait table in this conversation before confirm_trait_scope=True",
                **scope,
            }
        stamp_user_inputs(
            gwas_trait_ids=scope["trait_ids"],
            gwas_trait_preset=preset,
            gwas_validation_root=scope.get("gwas_validation_root"),
            gwas_trait_scope_confirmed=True,
            gwas_n=scope.get("discovery_n") or CFG.benchmark_gwas.get("discovery_n"),
            sources={"gwas_trait_ids": "user_confirmed"},
        )
        if len(scope["trait_ids"]) == 1:
            only = scope["traits"][0]
            stamp_user_inputs(
                trait_id=only["trait_id"],
                paths={"sumstats": only["sumstats_path"]},
            )
        out["gwas_trait_scope_confirmed"] = True
    return out


@mcp.tool()
@auxiliary_tool("gwas_scope")
def run_gwas_trait_scope(
    footprint_bed: str,
    out_name: str,
    trait_ids: list[str] | None = None,
    preset: str | None = None,
    gwas_validation_root: str | None = None,
    gwas_n: int | None = None,
    peaks: str | None = None,
    pip_bed: str | None = None,
    footprint_dir: str | None = None,
    ldsc_chroms: str | None = None,
    submit: bool = False,
    ensure_image: bool = True,
) -> dict[str, Any]:
    """Submit one ``run_gwas`` composite job per trait in the configured scope.

    Uses the same trait resolution as ``plan_gwas_trait_scope``. For a single trait,
    ``out_name`` is used as-is; otherwise each job is ``{out_name}_{trait_id}``.
    """
    from .gwas_trait_scope import resolve_trait_scope

    try:
        scope = resolve_trait_scope(
            CFG,
            trait_ids=trait_ids,
            preset=preset,
            gwas_validation_root=gwas_validation_root,
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    if not scope.get("trait_ids"):
        return {"ok": False, "error": "empty trait scope — set trait_ids or preset"}

    discovery = scope.get("discovery_n") or CFG.benchmark_gwas.get("discovery_n")
    n = gwas_n if gwas_n is not None else discovery
    jobs: list[dict[str, Any]] = []
    for row in scope.get("traits") or []:
        tid = str(row["trait_id"])
        label = out_name if len(scope["trait_ids"]) == 1 else f"{out_name}_{tid}"
        res = run_gwas(
            footprint_bed=footprint_bed,
            sumstats=str(row["sumstats_path"]),
            out_name=label,
            gwas_n=n,
            trait_id=tid,
            peaks=peaks,
            pip_bed=pip_bed,
            footprint_dir=footprint_dir,
            ldsc_chroms=ldsc_chroms,
            submit=submit,
            ensure_image=ensure_image,
        )
        jobs.append({"trait_id": tid, **res})
        if not res.get("ok"):
            return {"ok": False, "scope": scope, "jobs": jobs, "error": res.get("error")}

    return {
        "ok": True,
        "count": len(jobs),
        "trait_ids": scope["trait_ids"],
        "jobs": jobs,
        "scope": scope,
    }


@mcp.tool()
def plan_container_images(
    caller: str | None = None,
    downstream: list[str] | None = None,
    prep: list[str] | None = None,
    reference: list[str] | None = None,
    include_all_callers: bool = False,
    resolve_targets: bool = False,
    include_manifest: bool = False,
    only_missing_links: bool = False,
    image_keys: list[str] | None = None,
) -> dict[str, Any]:
    """List container images per workflow stage (caller steps + optional prep/downstream/ref).

    Source of truth: ``registry/tools.yaml`` command steps (``image: self|biotools|finemo``)
    and ``registry/analyses.yaml`` for peaks, motif, evaluate, mpbs_peak, LDSC, etc.
    Use before ``check_run_readiness`` / ``check_images`` to see what must exist under
    ``execution.containers_dir`` (Apptainer) or be pulled (Docker). Then
    ``pull_container_images(caller=...)`` or ``pull_container_images(names=[...])``
    for on-demand pulls.

    Args:
        caller: footprint method name (e.g. ``RGT-HINT``, ``ChromBPNet``). Omit with
            ``include_all_callers=True`` for a compact matrix of every caller.
        downstream: analysis stage names; default is motif/motif_import → evaluate → mpbs_peak.
        prep: upstream prep stages (``peaks``, ``scatac_pseudobulk``, …).
        reference: reference-cache stages (``hint_rgtdata``, ``peakseq_mapdir``, …); default
            is inferred from caller placeholders ({rgtdata}, {mapdir}, {scprinter_data}).
        include_all_callers: summary ``unique_images`` per caller (no step detail).
        resolve_targets: also resolve pull URIs without downloading (former
            ``resolve_container_pull_targets``).
        include_manifest: include ``registry/images.yaml`` rows (former ``list_images``).
        only_missing_links: with ``include_manifest``, keep only rows without a download link.
        image_keys: optional keys for ``resolve_targets`` when ``caller`` is omitted.
    """
    plan = plan_container_requirements(
        CFG,
        caller=caller,
        downstream=downstream,
        prep=prep,
        reference=reference,
        include_all_callers=include_all_callers,
    )
    if include_manifest:
        plan = {**plan, "manifest_images": list_images(only_missing_links=only_missing_links)}
    if resolve_targets:
        keys, key_source = _resolve_pull_image_keys(
            CFG,
            names=image_keys,
            caller=caller,
            downstream=downstream,
            prep=prep,
            reference=reference,
            include_all_callers=include_all_callers,
        )
        if not keys:
            plan = {
                **plan,
                "ok": False,
                "error": "no image keys — pass image_keys, caller=, or include_all_callers=True",
                "hint": "plan_container_images(caller='RGT-HINT') lists image_key per stage",
            }
        else:
            targets = _pull_targets_for_keys(CFG, keys)
            plan = {
                **plan,
                "ok": bool(targets) and plan.get("ok", True) is not False,
                "runtime": CFG.execution.container_runtime,
                "containers_dir": CFG.execution.containers_dir,
                "docker_registry_mirror": CFG.execution.docker_registry_mirror or None,
                "image_keys": keys,
                "key_source": key_source,
                "targets": targets,
                "note": "Apptainer: apptainer pull <image> <pull> on login node → .sif under containers_dir",
            }
    return plan


@mcp.tool()
def check_images(probe: bool = True, confirm_workdir: bool = False,
                 skip_workdir_check: bool = False) -> dict[str, Any]:
    """Resolve every caller's container image and check it is actually there.

    Complements check_registry, which validates command TEMPLATES: this validates
    the IMAGES those commands would run in. The two failures are unrelated — a
    perfectly valid template still dies instantly if the .sif it names does not
    exist.

    Worth running after any change to containers_dir, sif_suffix or sif_aliases,
    and after publishing new images. It is how the "all 17 .sif names are absent
    from the cluster" state would have been caught without a caller run.

    Remote ``probe=True`` requires confirmed workdir (``plan_workdir(confirm_workdir=True)``).
    Use ``probe=False`` to resolve registry paths locally without SSH.

    Args:
        probe: stat each image on the execution host. False resolves paths only,
            which is all that is possible without a reachable exec host.
        confirm_workdir: record user approval of ``runs_root``.
        skip_workdir_check: automation only.
    """
    if probe:
        wd = _workdir_gate(
            CFG, confirm=confirm_workdir, skip=skip_workdir_check, stage="check_images",
        )
        if wd:
            wd["note"] = (
                "Image presence is checked on the execution host. Confirm workdir first, "
                "or call check_images(probe=False) to resolve paths from registry only."
            )
            return wd

    reg = _registry()
    runtime = CFG.execution.container_runtime
    targets: list[tuple[str, dict[str, Any]]] = [
        (name, info["container"]) for name, info in reg.items()
        if isinstance(info, dict) and info.get("container")]
    targets += [(f"helper:{n}", h) for n, h in (CFG.helper_images or {}).items()]

    rows, missing = [], 0
    paths: dict[str, list[str]] = {}
    for name, cont in sorted(targets):
        img, pull = resolve_image(CFG, cont)
        row: dict[str, Any] = {"name": name, "image": img, "pull": pull or None}
        if not img:
            row["status"] = "unconfigured"
            missing += 1
        else:
            paths.setdefault(img, []).append(name)
            row["status"] = "resolved"
        rows.append(row)

    present: dict[str, bool] = {}
    if probe and paths and runtime == "apptainer":
        # One shell round-trip for all of them rather than one per image.
        script = "; ".join(f"test -f {shlex.quote(p)} && echo 'OK {p}' || echo 'MISS {p}'"
                           for p in paths)
        res = _executor().run(script, timeout=120, effect=False)
        if res.ok or res.stdout:
            for line in res.stdout.splitlines():
                if line.startswith(("OK ", "MISS ")):
                    tag, _, path = line.partition(" ")
                    present[path] = (tag == "OK")
    elif probe and paths and runtime == "docker":
        script = "; ".join(
            f"docker image inspect {shlex.quote(p)} >/dev/null 2>&1 && echo 'OK {p}' "
            f"|| echo 'MISS {p}'" for p in paths)
        res = _executor().run(script, timeout=180, effect=False)
        for line in (res.stdout or "").splitlines():
            if line.startswith(("OK ", "MISS ")):
                tag, _, path = line.partition(" ")
                present[path] = (tag == "OK")

    for row in rows:
        if row.get("image") in present:
            ok = present[row["image"]]
            row["present"] = ok
            if not ok:
                row["status"] = "MISSING"
                missing += 1

    out: dict[str, Any] = {
        "ok": missing == 0, "runtime": runtime, "probed": bool(present),
        "containers_dir": CFG.execution.containers_dir,
        "sif_suffix": CFG.execution.sif_suffix or None,
        "sif_aliases": CFG.execution.sif_aliases or {},
        "n_missing": missing, "images": rows,
    }
    if missing and present:
        if runtime == "docker":
            out["hint"] = (
                "Docker mode: the image pull is covered by the one plan agreement. "
                "Pass confirm_pull=True from that agreement. Do not ask again. "
                "See registry/images.yaml docker_url."
            )
        else:
            out["hint"] = ("Set execution.sif_suffix / sif_aliases in the config to map "
                           "registry names onto the filenames on this machine, or put the "
                           "published images in containers_dir.")
    if not present and probe:
        out["note"] = ("Could not reach the execution host to stat the images; paths "
                       "are resolved but unverified.")
    return out


@mcp.tool()
def check_run_readiness(
    caller: str,
    bam: str | None = None,
    peaks: str | None = None,
    fragments: str | None = None,
    fastq_r1: str | None = None,
    assay: str | None = None,
    genome: str | None = None,
    motif_db: str | None = None,
    chip_bed: str | None = None,
    tf: str | None = None,
    extra: dict[str, str] | None = None,
    probe: bool = True,
    phase: str = "preliminary",
    downstream: list[str] | None = None,
) -> dict[str, Any]:
    """Preflight user data, shared references, and execution environment for a caller.

    The probe runs on the execution host named for this conversation, including
    after this process is replaced. ``next_steps`` names a download or an image
    pull only for a path that host reported missing. A failed connection does
    not count as a missing file.

    Run the preliminary check once the caller and the raw input are known.
    A file already in this method's final format goes straight on. For most
    callers that format is a BAM; TraceBIND also accepts fragments, and
    ACCESS-ATAC reads the original BAM. A precursor is converted by a generic
    tool — pseudo-bulk, BEDPE aggregation, deaminase alignment, or
    pseudo-cutsite — whichever output the method still needs. CRAM and SAM
    are normalized to BAM inside ``prepare_run``. After a conversion, call
    this again with ``phase='caller'``; that check uses the same format, so
    a product that is still a precursor names the next tool. ACCESS-ATAC
    does not require a peaks file.

    Probes the execution host in one batched ``test -e`` (not the MCP laptop).

    Checks: registry required inputs; every ``{placeholder}`` the caller uses;
    genome build (``hg38`` default, ``mm39`` / ``GRCm39`` selects golden_path_mm39);
    RGT-HINT ``rgtdata`` / scPrinter cache / DNase2TF mapdir when applicable;
    ``drivers_dir``; caller + biotools container images when ``probe=True``.

    Follow ``next_steps`` until ``ok``. ``input_route='preprocess'`` names the
    prep tool to run before the caller-phase check. ``input_route='direct'``
    means the supplied file is already the caller's input format.

    Args:
        caller: registry name (see list_callers).
        bam: input BAM on the execution host. Optional while scATAC fragments
            still have to be aggregated. A demo plan uses its declared BAM
            when this is omitted.
        peaks: peaks BED when required. Optional until pseudo-bulk or MACS2
            has written it. A demo plan uses its declared peaks when this is omitted.
        fragments: scATAC fragments, or a fragment file passed instead of a BAM.
        fastq_r1: deaminase FASTQ. The preliminary check accepts this instead
            of a BAM when the assay still has to build one.
        assay: DNase-seq / ATAC-seq / scATAC-seq / deaminase-based assay. A caller that does not list this assay asks the user to choose again.
        genome: hg38 | mm39 | GRCm39 — selects reference FASTA/chrom.sizes paths.
        motif_db: override motif DB path.
        chip_bed: supervised callers (BinDNase).
        tf: supervised / motif prep.
        extra: extra template placeholders (e.g. custom blacklist path for mm39).
        probe: stat paths and images on the execution host (default True).
        phase: ``preliminary`` (default) or ``caller``. The caller phase
            requires the BAM and peaks preparation produced. ACCESS-ATAC does
            not require peaks.
    """
    from .execution_session import restore_execution_session

    restore_execution_session(CFG)
    filled = _with_declared_demo(
        bam=bam, peaks=peaks, fragments=fragments, assay=assay,
        genome=genome, motif_db=motif_db, chip_bed=chip_bed, tf=tf,
    )
    bam = filled["bam"]
    peaks = filled["peaks"]
    fragments = filled["fragments"]
    assay = filled["assay"]
    genome = filled["genome"]
    motif_db = filled["motif_db"]
    chip_bed = filled["chip_bed"]
    tf = filled["tf"]
    paths: list[str] = []
    reg = _registry()
    build_probe = _check_run_readiness(
        CFG, reg, caller, bam=bam, peaks=peaks, fragments=fragments,
        fastq_r1=fastq_r1, assay=assay, genome=genome, motif_db=motif_db,
        chip_bed=chip_bed, tf=tf, extra=extra, exists={}, probe_images=True,
        phase=phase, downstream=downstream,
    )
    for row in build_probe.get("paths") or []:
        p = row.get("path")
        if isinstance(p, str) and p.startswith("/"):
            paths.append(p)
    for row in build_probe.get("images") or []:
        img = row.get("image")
        if isinstance(img, str) and img.startswith("/"):
            paths.append(img)
    if bam:
        paths.append(bam)
    if peaks:
        paths.append(peaks)
    if fragments:
        paths.append(fragments)
    if fastq_r1:
        paths.append(fastq_r1)
    path_states: dict[str, str] = {}
    exists: dict[str, bool] = {}
    if probe:
        from .executor import Executor

        ex = Executor(CFG.execution)
        probed = ex.probe_paths(paths)
        for path, status in probed.items():
            path_states[path] = status.state
            exists[path] = status.state == "present"
        image_paths = [
            path for path in paths
            if path_states.get(path) == "missing" and path.endswith(".sif")
        ]
        for path, pull_state in ex.probe_pull_states(image_paths).items():
            if pull_state in {"installing", "failed"}:
                path_states[path] = pull_state
                exists[path] = False
    out = _check_run_readiness(
        CFG, reg, caller, bam=bam, peaks=peaks, fragments=fragments,
        fastq_r1=fastq_r1, assay=assay, genome=genome, motif_db=motif_db,
        chip_bed=chip_bed, tf=tf, extra=extra, exists=exists,
        path_states=path_states, probe_images=probe, phase=phase,
        downstream=downstream,
    )
    out["execution"] = {
        "mode": CFG.execution.mode,
        "scheduler": CFG.execution.scheduler,
        "container_runtime": CFG.execution.container_runtime,
        "runs_root": CFG.runs_root,
    }
    try:
        from .independent_caller import assess_on_executor

        entry = get_caller(reg, caller)
        genome_confirmed = not any(
            "genome confirmation: required" in str(w) for w in (out.get("warnings") or [])
        )

        class _ProbeSpec:
            output_dir = out.get("output_dir") or "/placeholder/out"

        ex = _executor()
        asm = assess_on_executor(
            CFG,
            caller,
            entry,
            _ProbeSpec(),
            ex,
            genome_confirmed=genome_confirmed,
            params={
                "bam": bam or "",
                "peaks": peaks or "",
                "genome": genome or "",
            },
        )
        out["plan_ready"] = asm.get("plan_ready")
        out["execution_ready"] = asm.get("execution_ready")
        out["execution_gaps"] = list(asm.get("missing") or [])
        deferred_inputs = set(out.get("caller_inputs_deferred") or [])
        if deferred_inputs:
            out["execution_gaps"] = [
                gap for gap in out["execution_gaps"]
                if not (
                    str(gap).startswith("input:")
                    and str(gap).split(":", 1)[1] in deferred_inputs
                )
            ]
        out["execution_probe"] = asm.get("execution_probe") or {}
    except Exception as exc:
        out["execution_assessment_error"] = str(exc)
    return out


@mcp.tool()
def check_registry() -> dict[str, Any]:
    """Validate every command template in the registries.

    Reports placeholders that nothing can fill. This is the only check that
    catches a typo like {fimo_rot}: _SafeDict leaves an unmatched placeholder
    intact, the drivers read a "{"-prefixed value as "not supplied", and the run
    proceeds with a silently missing input rather than failing.

    Run it after editing registry/tools.yaml, registry/analyses.yaml, or a user
    overlay (registry/user_tools.yaml).
    """
    from .runs import KNOWN_PLACEHOLDERS, load_analyses, placeholders_in, validate_registry
    tools = _registry()
    analyses = load_analyses()
    shipped = {n: e for n, e in tools.items() if e.get("origin") != "user"}
    problems = validate_registry(shipped) + validate_registry(analyses)
    # User entries additionally face the full standard-input contract check.
    for name, entry in tools.items():
        if entry.get("origin") == "user":
            problems += _validate_method_entry(
                name, entry, known_placeholders=KNOWN_PLACEHOLDERS)
    used: set[str] = set()
    for d in (tools, analyses):
        for e in d.values():
            used |= placeholders_in(e)
    return {"ok": not problems,
            "problems": problems,
            "user_methods": sorted(n for n, e in tools.items()
                                   if e.get("origin") == "user"),
            "entries_checked": len(tools) + len(analyses),
            "placeholders_used": sorted(used),
            "placeholders_never_used": sorted(KNOWN_PLACEHOLDERS - used)}


@mcp.tool()
def server_config() -> dict[str, Any]:
    """Report the active execution backend (mode, scheduler, container, paths)."""
    from .execution_session import open_execution_question, public_execution, restore_execution_session

    restore_execution_session(CFG)
    ex = CFG.execution
    wd = _plan_workdir(CFG)
    cfg_loaded = bool(getattr(CFG, "config_loaded", True))
    pending = open_execution_question(CFG)
    shown = public_execution(CFG)
    execution = {
        **shown,
        "containers_dir": ex.containers_dir,
        "drivers_mount": ex.drivers_mount,
        "gpu_partition": ex.slurm.gpu_partition if shown["decided"] else "",
    }
    return {
        "server": CFG.server_name,
        "config": {
            "path": getattr(CFG, "config_path", ""),
            "loaded": cfg_loaded,
            "helper_images": sorted((CFG.helper_images or {}).keys()),
            **({} if cfg_loaded else {
                "warning": (
                    "config file was not loaded — server should not have started. "
                    "Check FOOTPRINT_MCP_CONFIG or read_workspace_snapshot for a saved run."
                )}),
        },
        "workspace_snapshots": wd.get("workspace_snapshots"),
        "execution": execution,
        "drivers": {"local": str(CFG.drivers_local), "staged": CFG.drivers_dir},
        "references": {"genome": CFG.genome, "genome_fasta": CFG.genome_fasta,
                       "genome_fasta_mm39": CFG.genome_fasta_mm39,
                       "chrom_sizes_mm39": CFG.chrom_sizes_mm39,
                       "blacklist_mm39": CFG.blacklist_mm39,
                       "motif_db": CFG.motif_db},
        "runs_root": CFG.runs_root,
        "pipeline_repo": CFG.pipeline_repo,
        "config_workdir": getattr(CFG, "config_workdir", ""),
        "reference_cache_dir": CFG.reference_cache_dir,
        "benchmark_data_dir": CFG.benchmark_data_dir,
        "benchmark_fetch": getattr(CFG, "benchmark_fetch", None) or {},
        "workdir": wd.get("workdir"),
        "workspace": wd.get("workspace"),
        "workdir_confirmed": wd.get("confirmed"),
        "workdir_needs_confirmation": wd.get("needs_confirmation"),
        "needs_input": bool(pending),
        "missing": list(pending.get("missing") or []),
        "question": pending.get("question"),
        "registry": str(CFG.registry_path),
        "user_registry_paths": [str(p) for p in (CFG.user_registry_paths or [])],
        "user_images_manifest": str(CFG.user_images_path) if CFG.user_images_path else "",
        "user_methods": _USER_METHOD_CONFIG.get("custom_callers", []),
        "benchmark_results": str(CFG.benchmark_results),
        "benchmark_measured": _benchmark().is_measured,
        "note": pending.get("question") or (
            "Call plan_workdir() and confirm with the user before prepare_run / fetch."
        ),
    }


# --------------------------------------------------------------------------
# Resources
# --------------------------------------------------------------------------
@mcp.resource("footprint://registry")
def registry_resource() -> str:
    """The full caller registry as JSON."""
    return json.dumps(_registry(), indent=2)


@mcp.resource("footprint://benchmark")
def benchmark_resource() -> str:
    """The active benchmark results (measured or placeholder) as JSON."""
    b = _benchmark()
    return json.dumps({"source": b.source, "measured": b.is_measured, "path": b.path,
                       "metric_directions": b.metric_directions, "records": b.records}, indent=2)


@mcp.resource("footprint://images")
def images_resource() -> str:
    """The container image download manifest (placeholder links) as JSON."""
    manifest = yaml.safe_load(CFG.images_manifest.read_text()) if CFG.images_manifest.is_file() else {}
    return json.dumps(manifest or {}, indent=2)


@mcp.resource("footprint://demo-states")
def demo_states_resource() -> str:
    """Six verified demo states: bulk, scATAC, and BMMC, each motif category.

    Built from the shipped demo configuration. Scale units stay on that
    configuration: bulk reads, single-cell cells. This does not run a demo.
    """
    from .demo_packages import demo_configuration

    config = demo_configuration()
    strategies = []
    for row in config.get("motif_strategies") or []:
        if isinstance(row, dict):
            strategies.append({
                "id": row.get("id"),
                "recorded_caller": row.get("recorded_caller"),
            })
    states = []
    scenarios = config.get("scenarios") if isinstance(config.get("scenarios"), dict) else {}
    for name, body in scenarios.items():
        if not isinstance(body, dict) or name == "singlecell":
            continue
        compute = body.get("compute") if isinstance(body.get("compute"), dict) else {}
        scale = compute.get("library_scale") if isinstance(compute.get("library_scale"), dict) else {}
        states.append({
            "scenario": name,
            "assay": body.get("assay"),
            "genome": (body.get("plan_request") or {}).get("genome") if isinstance(body.get("plan_request"), dict) else None,
            "packages": body.get("packages"),
            "scale_field": scale.get("field"),
            "scale_unit": scale.get("unit"),
            "n_reads": (compute.get("n_reads") if name == "bulk" else None),
            "strategies": strategies,
            "preparation_tool": "prepare_demo",
            "not_a_caller_run": True,
        })
    return json.dumps({
        "states": states,
        "caller_rule": config.get("caller_rule"),
        "scale_rule": "bulk uses reads; scATAC and BMMC use cells; do not send cells to a bulk reads model",
    }, indent=2)


@mcp.tool()
def plan_autonomous_workflow(
    session_name: str | None = None,
    phases: list[str] | None = None,
    dataset: str | None = None,
    caller: str | None = None,
    out_name: str | None = None,
    run_evaluate: bool = True,
    use_pipeline: bool | None = None,
    skip_setup: bool = False,
    poll_interval_sec: int = 120,
    max_wait_hours: float = 168,
    confirm_autonomous_config: bool = False,
) -> dict[str, Any]:
    """Preview an unattended run from the confirmed ``plan_request``.

    Phases are chosen from ``data_source`` / ``input_mode``: catalog
    ``setup→preprocess→benchmark``; user BAM ``setup→prep_chain→caller→downstream``;
    external BED ``setup→external_evaluate``. After review, call
    ``run_autonomous_workflow(confirm_autopilot=True)``.
    """
    from .autopilot_config import audit_autopilot_configuration
    from .confirmation_policy import confirmation_satisfied
    from .request_plan import current_request_plan, stamp_user_inputs
    from .user_inputs import paths_of
    from .workflow_autopilot import build_manifest

    plan, err = require_confirmed_plan()
    if err:
        return err
    assert plan is not None
    user_inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    if plan.get("data_source") == "user_paths" and not paths_of(user_inputs):
        return {
            "ok": False,
            "error": "user_paths needs file paths from the user (bam, cram, peaks, fragments, GWAS, or a phenotype table)",
            "next": "Pass the paths to plan_request before confirming. Do not fill them from a benchmark template.",
        }
    name = session_name or out_name or f"{plan.get('caller') or 'run'}_{plan.get('dataset') or 'session'}"
    manifest = build_manifest(
        CFG,
        request_plan=plan,
        user_inputs=user_inputs,
        session_name=str(name),
        phases=phases,
        dataset=dataset,
        caller=caller,
        out_name=out_name,
        run_evaluate=run_evaluate,
        use_pipeline=use_pipeline,
        poll_interval_sec=poll_interval_sec,
        max_wait_hours=max_wait_hours,
        skip_setup=skip_setup,
    )
    from .figure_plan import bind_delivery, plan_for_request

    manifest["figure_plan"] = plan_for_request(plan, user_inputs, manifest.get("phases") or [])
    manifest["figure_delivery"] = bind_delivery(manifest["figure_plan"])
    audit = audit_autopilot_configuration(plan, user_inputs, manifest.get("phases") or [])
    out: dict[str, Any] = {
        "ok": audit.get("ready"),
        "preview": True,
        "manifest": manifest,
        "figure_plan": manifest["figure_plan"],
        "figure_delivery": manifest["figure_delivery"],
        "phases": manifest.get("phases"),
        "config_audit": audit.get("config_audit"),
        "missing": audit.get("missing"),
        "next": audit.get("next"),
    }
    if confirm_autonomous_config:
        if not confirmation_satisfied("autonomous_config", confirm_autonomous_config):
            return {
                "ok": True,
                "failed": False,
                "executed": False,
                "submitted": False,
                "needs_confirmation": True,
                "status": "needs_confirmation",
                "reason": "autonomous_config_not_confirmed",
                "question": "Confirm the configuration audit in this conversation before confirm_autonomous_config=True.",
                "config_audit": audit.get("config_audit"),
            }
        blocking = [
            item for item in (audit.get("missing") or [])
            if item != "autopilot_config_confirmed"
        ]
        if blocking:
            return {
                "ok": True,
                "failed": False,
                "executed": False,
                "submitted": False,
                "needs_confirmation": True,
                "status": "needs_confirmation",
                "reason": "configuration_incomplete",
                "question": "The manifest can be built after these configuration items are supplied: "
                + ", ".join(str(item) for item in blocking),
                "missing": blocking,
                "config_audit": audit.get("config_audit"),
                "next": audit.get("next"),
            }
        stamp_user_inputs(autopilot_config_confirmed=True)
        user_inputs = {**user_inputs, "autopilot_config_confirmed": True}
        out["ok"] = True
        out["missing"] = []
        out["plan"] = current_request_plan()
        out["autopilot_config_confirmed"] = True
        out["next"] = "run_autonomous_workflow(confirm_autopilot=True)"
    return out


@mcp.tool()
def run_autonomous_workflow(
    confirm_autopilot: bool = False,
    session_name: str | None = None,
    phases: list[str] | None = None,
    dataset: str | None = None,
    caller: str | None = None,
    out_name: str | None = None,
    run_evaluate: bool = True,
    use_pipeline: bool | None = None,
    skip_setup: bool = False,
    poll_interval_sec: int = 120,
    max_wait_hours: float = 168,
    submit: bool = True,
    run_inline: bool = False,
) -> dict[str, Any]:
    """Start unattended execution (catalog or user_paths) through planned phases.

    Requires ``plan_request(..., confirm=True)`` and user-provided paths for user data.
    ``confirm_autopilot=True`` waives the ``autopilot`` gate and enables in-run confirms.

    On Slurm, one progress job advances every phase and waits for each submitted
    job. This call returns that job id. ``workflow_health`` and ``setup_health``
    read its status. The MCP process does not stay connected. Without Slurm, the
    phase loop still runs in this process. ``run_inline`` does not move
    orchestration onto the remote host.

    Progress: ``{runs_root}/_autopilot/<session>/autopilot.log`` and ``autopilot_state.json``.
    """
    from .autopilot_config import audit_autopilot_configuration
    from .confirmation_policy import confirmation_satisfied
    from .user_inputs import paths_of
    from .workflow_autopilot import (
        build_manifest,
        start_autopilot,
    )

    if not confirmation_satisfied("autopilot", confirm_autopilot):
        return {
            "ok": True,
            "failed": False,
            "executed": False,
            "submitted": False,
            "needs_confirmation": True,
            "status": "needs_confirmation",
            "reason": "autopilot_not_confirmed",
            "question": (
                "The unattended run is not confirmed. "
                "Confirm that setup, preprocess, and benchmark will run and that jobs will be polled, "
                "then call run_autonomous_workflow(confirm_autopilot=True)."
            ),
        }
    plan, err = require_confirmed_plan()
    if err:
        return err
    assert plan is not None
    user_inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    if plan.get("data_source") == "user_paths" and not paths_of(user_inputs):
        return {
            "ok": False,
            "error": "user_paths needs file paths from the user",
            "next": "Pass bam, peaks, fragments, or GWAS paths to plan_request before confirming.",
        }
    if not user_inputs.get("autopilot_config_confirmed"):
        return {
            "ok": False,
            "error": "the unattended config is not locked at the confirm stage",
            "next": (
                "plan_autonomous_workflow() shows config_audit; after the missing items are filled, "
                "plan_autonomous_workflow(confirm_autonomous_config=True)"
            ),
        }
    name = session_name or out_name or f"{plan.get('caller') or 'run'}_{plan.get('dataset') or 'session'}"
    manifest = build_manifest(
        CFG,
        request_plan=plan,
        user_inputs=user_inputs,
        session_name=str(name),
        phases=phases,
        dataset=dataset,
        caller=caller,
        out_name=out_name,
        run_evaluate=run_evaluate,
        use_pipeline=use_pipeline,
        poll_interval_sec=poll_interval_sec,
        max_wait_hours=max_wait_hours,
        skip_setup=skip_setup,
    )
    from .figure_plan import bind_delivery, plan_for_request

    manifest["figure_plan"] = plan_for_request(plan, user_inputs, manifest.get("phases") or [])
    manifest["figure_delivery"] = bind_delivery(manifest["figure_plan"])
    audit = audit_autopilot_configuration(plan, user_inputs, manifest.get("phases") or [])
    if not audit.get("ready"):
        return {
            "ok": False,
            "error": "the config audit did not pass, so Autopilot cannot start",
            "missing": audit.get("missing"),
            "config_audit": audit.get("config_audit"),
            "next": audit.get("next"),
        }
    from .workflow_autopilot import _utc_now

    from .autopilot_config import freeze_autopilot_config

    manifest["autopilot_confirmed_at"] = _utc_now()
    manifest["frozen_config"] = freeze_autopilot_config(plan, user_inputs)
    manifest["require_task_lifecycle"] = True
    from .task_plan import enter_formal_workflow

    bound = enter_formal_workflow(manifest)
    if not bound.get("ok"):
        return {
            "ok": False,
            "submitted": False,
            "error": bound.get("error") or "the task plan is not frozen",
            "task_id": manifest.get("task_id"),
            "context_handle": bound.get("context_handle") or manifest.get("context_id"),
            "lifecycle": manifest.get("lifecycle"),
            "validation": bound.get("validation"),
            "next": (
                "The shared task plan is not frozen, so execution did not start. "
                "Pass this task_id when the blockers are resolved."
            ),
        }
    # run_inline remains in the tool signature. Orchestration is always local.
    del run_inline

    if submit and str(CFG.execution.scheduler) == "slurm" and str(CFG.execution.slurm.partition or "").strip():
        from .confirmed_run import _read_record, remember_confirmed_run, schedule_confirmed_run
        from .execution_entry import auxiliary_authorization

        remember_confirmed_run(CFG, bound.get("formal_plan") or plan)
        with auxiliary_authorization("setup"):
            schedule_confirmed_run(CFG, bound.get("formal_plan") or plan, formal=True)
        record = _read_record(CFG)
        driver_id = str(record.get("driver_job_id") or "")
        if driver_id:
            return {
                "ok": True,
                "submitted": True,
                "orchestrator": "slurm",
                "progress_driver": {
                    "job_id": driver_id,
                    "scheduler": "slurm",
                    "partition": record.get("partition") or CFG.execution.slurm.partition,
                },
                "manifest_path": manifest.get("manifest_path"),
                "next": (
                    f"Slurm job {driver_id} advances every phase of the confirmed plan and waits for each job. "
                    "Use workflow_health to query it. MCP does not stay connected, and a second progress job is not started."
                ),
            }
        error = str(record.get("error") or "the progress job was not accepted")
        return {
            "ok": False,
            "submitted": False,
            "orchestrator": "slurm",
            "executes": False,
            "error": error,
            "status": "needs_resolution",
            "reason": error,
            "question": (
                f"The confirmed plan did not start a Slurm progress job: {error}. "
                "Fix that submission error. Do not start a second local run."
            ),
            "manifest_path": manifest.get("manifest_path"),
        }

    return start_autopilot(CFG, manifest, submit=submit)


@mcp.resource("footprint://config")
def config_resource() -> str:
    """The active server/execution configuration as JSON."""
    return json.dumps(server_config(), indent=2)


@mcp.resource("footprint://guide")
def guide_index_resource() -> str:
    """Index of operator contracts. Read one slug; do not load audits."""
    from .operator_guide import guide_index

    return json.dumps(guide_index(), indent=2)


def _register_guide_documents() -> None:
    from .operator_guide import ON_DEMAND, guide_document

    def bind(slug: str, when: str):
        def reader() -> str:
            return json.dumps(guide_document(slug), indent=2)

        reader.__name__ = "guide_" + slug.replace("-", "_")
        reader.__doc__ = when
        return reader

    for slug, _filename, when in ON_DEMAND:
        mcp.resource(f"footprint://guide/{slug}")(bind(slug, when))


_register_guide_documents()


@mcp.resource("footprint://runtime")
def runtime_constitution_resource() -> str:
    """Constitution body. A listing is not a read; this response is the read."""
    from .runtime_knowledge import constitution_path, session_bootstrap

    state = session_bootstrap("")
    return json.dumps(
        {
            "delivery": "returned_to_client",
            "core_state": state.get("core_state"),
            "ready": state.get("ready"),
            "version": state.get("version"),
            "body": constitution_path().read_text(encoding="utf-8"),
        },
        indent=2,
    )


@mcp.resource("footprint://knowledge")
def knowledge_index_resource() -> str:
    """Task index. Entries here are accessible, not yet read."""
    from .runtime_knowledge import knowledge_index

    return json.dumps(knowledge_index(), indent=2)


@mcp.tool()
def plan_remediation(
    last_tool: str,
    last_result: dict[str, Any],
    caller: str | None = None,
    bam: str | None = None,
    peaks: str | None = None,
    assay: str | None = None,
    genome: str | None = None,
    run_dir: str | None = None,
) -> dict[str, Any]:
    """Plan bounded recovery after a structured tool failure (read-only).

    Parses ``next_steps`` / ``missing`` from the last payload, filters to the
    confirmed ``plan_request`` ``setup_tools``, and labels which steps are safe
    to run via ``run_remediation`` (probe tools only).

    Does not waive confirmation gates or execute downloads.

    Args:
        last_tool: MCP tool name that returned the failure.
        last_result: the full dict returned by that tool (``ok: false`` payload).
        caller/bam/peaks/assay/genome: context for follow-up ``check_run_readiness``.
        run_dir: optional, recorded in the audit log only.
    """
    from .remediation import (
        RemediationContext,
        append_audit,
        build_remediation_plan,
    )
    from .request_plan import current_request_plan

    plan = current_request_plan() or {}
    confirmed = bool(plan.get("confirmed")) and not plan.get("open")
    ctx = RemediationContext(
        caller=caller or plan.get("caller"),
        bam=bam,
        peaks=peaks,
        assay=assay or plan.get("assay"),
        genome=genome or plan.get("genome"),
        run_dir=run_dir,
    )
    out = build_remediation_plan(
        last_tool,
        last_result,
        setup_tools=list(plan.get("setup_tools") or []),
        context=ctx,
        plan_confirmed=confirmed,
    )
    append_audit({
        "phase": "plan",
        "last_tool": last_tool,
        "audit_id": out.get("audit_id"),
        "plan_fingerprint": out.get("plan_fingerprint"),
        "category": out.get("category"),
        "eligible": out.get("eligible"),
        "steps": out.get("steps"),
        "caller": ctx.caller,
        "run_dir": run_dir,
    })
    out["audit_path"] = str(__import__("mcp_footprint.remediation", fromlist=["audit_log_path"]).audit_log_path())
    return out


@mcp.tool()
@auxiliary_tool("remediation")
def run_remediation(
    steps: list[dict[str, Any]],
    plan_fingerprint: str,
    confirm_auto_remediate: bool = False,
    dry_run: bool = True,
    max_steps: int = 5,
    audit_id: str = "",
) -> dict[str, Any]:
    """Run probe-class remediation steps from ``plan_remediation`` (audited).

    Only ``auto_executable`` steps whose tool is in the probe whitelist run here.
    Mutating setup (pull, ensure_*, prepare_run) stays on normal confirm gates.

    Requires ``confirm_auto_remediate=True`` or a waived ``auto_remediate`` gate.

    Args:
        steps: copy of ``plan_remediation`` ``steps`` unchanged.
        plan_fingerprint: must match ``plan_remediation.plan_fingerprint``.
        confirm_auto_remediate: user opted in this turn.
        dry_run: when true, list what would run without calling probes.
        max_steps: cap on auto_executable probe steps (default 5).
        audit_id: optional id from plan for log correlation.
    """
    from .remediation import append_audit, execute_probe_step, run_remediation_steps
    from .request_plan import current_request_plan, setup_gate

    if not confirmation_satisfied("auto_remediate", confirm_auto_remediate):
        return {
            "ok": False,
            "needs_confirmation": True,
            "error": "auto_remediate not confirmed",
            "next": (
                "User OK → run_remediation(..., confirm_auto_remediate=True), "
                "or confirmation_policy(waive=['auto_remediate']) and pass waived_gates."
            ),
        }

    plan = current_request_plan() or {}
    for row in steps or []:
        tool = str((row or {}).get("tool") or "")
        if tool in {"check_run_readiness", "check_images", "plan_container_images", "server_config"}:
            continue
        gate = setup_gate(tool)
        if gate:
            return {
                "ok": False,
                "error": f"step {tool} blocked by request plan",
                "setup_gate": gate,
            }

    outcome = run_remediation_steps(
        list(steps or []),
        setup_tools=list(plan.get("setup_tools") or []),
        plan_fingerprint_expected=plan_fingerprint,
        max_steps=max(1, min(int(max_steps), 10)),
        dry_run=bool(dry_run),
        execute=execute_probe_step,
    )
    outcome["audit_id"] = audit_id or None
    outcome["dry_run"] = bool(dry_run)
    append_audit({
        "phase": "run",
        "audit_id": audit_id or outcome.get("plan_fingerprint"),
        "plan_fingerprint": plan_fingerprint,
        "dry_run": dry_run,
        "executed": outcome.get("executed"),
        "errors": outcome.get("errors"),
        "ok": outcome.get("ok"),
    })
    return outcome


def dry_run_independent_preparation(
    selected_address: str,
    addresses_json: str,
    sample: str = "",
    assay: str = "",
    genome: str = "",
    dataset_id: str | None = None,
    bam: str | None = None,
    bam_index: str | None = None,
    peaks: str | None = None,
    fragments: str | None = None,
    fragments_index: str | None = None,
    barcodes: str | None = None,
    fastq_r1: str | None = None,
    fastq_r2: str | None = None,
    bedpe: str | None = None,
    mode: str | None = None,
    bam_layout: str | None = None,
    downsample_pct: int = 100,
    downsample_seed: int = 0,
    caller: str | None = None,
) -> dict[str, Any]:
    """Dry-run MCP-owned preparation on one address. Does not replace prepare_run.

    Does not download resources, generate indexes, create output directories,
    execute scientific drivers, or submit Slurm. A missing index URL is planned
    as local generation when the dataset manifest says so, and is not validated
    by this call. An empty genome stays unresolved and is not hg38.
    """
    from .mcp_preparation import independent_preparation_report

    try:
        parsed = json.loads(addresses_json)
    except json.JSONDecodeError as exc:
        return {
            "ok": False, "action": "dry_run", "downloaded": False,
            "generated": False, "submitted": False, "executed": False,
            "error": f"addresses_json is not valid JSON: {exc}",
        }
    if not isinstance(parsed, list):
        return {
            "ok": False, "action": "dry_run", "downloaded": False,
            "generated": False, "submitted": False, "executed": False,
            "error": "addresses_json must be a JSON list of one address object per host.",
        }
    return independent_preparation_report(
        selected_address=selected_address, addresses=parsed, sample=sample,
        assay=assay, genome=genome, dataset_id=dataset_id, bam=bam,
        bam_index=bam_index, peaks=peaks, fragments=fragments,
        fragments_index=fragments_index, barcodes=barcodes, fastq_r1=fastq_r1,
        fastq_r2=fastq_r2, bedpe=bedpe, mode=mode, bam_layout=bam_layout,
        downsample_pct=downsample_pct, downsample_seed=downsample_seed, caller=caller,
    )


def generate_dataset_index(
    dataset_id: str,
    role: str,
    address_json: str,
    benchmark_input: str = "",
    install_input: str = "",
) -> dict[str, Any]:
    """Generate one derived index for one dataset role on one address.

    This is explicit. Dry-run and prepare_run do not call it. It does not
    download data, submit Slurm, pull images, or mark the dataset ready.
    """
    from .mcp_preparation import generate_dataset_index as _generate_dataset_index

    refused = {
        "ok": False, "action": "generate_dataset_index", "downloaded": False,
        "generated": False, "submitted": False, "executed": False,
        "dataset_ready": False, "dataset_id": dataset_id, "role": role,
        "status": "unsupported",
    }
    try:
        parsed = json.loads(address_json)
    except json.JSONDecodeError as exc:
        return {**refused, "error": f"address_json is not valid JSON: {exc}"}
    if not isinstance(parsed, dict):
        return {**refused, "error": "address_json must be one address object, not a list."}
    return _generate_dataset_index(
        dataset_id=dataset_id,
        role=role,
        address=parsed,
        benchmark_input=benchmark_input,
        install_input=install_input,
    )


# Snapshot identity after this module has loaded its tools and helpers.
install_runtime_guard(mcp)


def _assert_product_surface() -> None:
    from .product_surface import PRODUCT_TOOL_LIMIT, enforce_product_surface

    names = enforce_product_surface(mcp)
    log.info(
        "Footprint product surface: %s tools (limit %s)",
        len(names),
        PRODUCT_TOOL_LIMIT,
    )


def main() -> None:
    from .release_surface import apply_release_surface
    from .execution_session import restore_execution_session
    from .confirmed_run import resume_confirmed_run_if_needed

    # Allowlist first so Clean hide-set operates on the formal surface only.
    _assert_product_surface()
    apply_release_surface(mcp)
    restore_execution_session(CFG)
    resume_confirmed_run_if_needed(CFG)
    log.info("Starting %s (mode=%s scheduler=%s)", CFG.server_name,
             CFG.execution.mode, CFG.execution.scheduler)
    serve(mcp)


from .runtime_knowledge import stamp_tool_contracts

stamp_tool_contracts(mcp)


if __name__ == "__main__":
    # python -m mcp_footprint.server uses the same gate as python -m mcp_footprint.
    from mcp_footprint.__main__ import run

    raise SystemExit(run())

"""User-path (non-catalog) stages for workflow_autopilot."""

from __future__ import annotations

from typing import Any

from .config import Config
from .executor import Executor
from .external_inputs import plan_external_evaluate_workflow
from .prep_chain import infer_input_kind, plan_prep_chain as build_prep_chain_plan
from .registry import normalize_assay
from .user_inputs import user_inputs_from_manifest
from .request_plan import inject_plan_for_autopilot
from .runs import ANNOTATIONS_NAME, SCORED_BED_NAME, motif_stage_for_caller


def tool_confirms_from_manifest(manifest: dict[str, Any]) -> dict[str, bool]:
    """Only confirms recorded in ``frozen_config`` at start — no silent defaults."""
    frozen = manifest.get("frozen_config") or {}
    return dict(frozen.get("tool_confirms") or {})


def resolve_phases(request_plan: dict[str, Any], user_inputs: dict[str, Any]) -> list[str]:
    from .task_plan import phase_order

    locked = phase_order(request_plan)
    if locked:
        return locked
    data_source = request_plan.get("data_source")
    input_mode = request_plan.get("input_mode")
    if data_source == "benchmark_template" and request_plan.get("dataset"):
        return ["setup", "preprocess", "benchmark"]
    if input_mode == "evaluate_external_only":
        return ["setup", "external_evaluate"]
    phases = ["setup"]
    if _prep_chain_steps(request_plan, user_inputs):
        phases.append("prep_chain")
    phases.append("caller")
    stages = set(request_plan.get("stages") or [])
    if stages - {"caller"}:
        phases.append("downstream")
    return phases


def _paths(user_inputs: dict[str, Any]) -> dict[str, str]:
    raw = user_inputs.get("paths") or {}
    return {str(k): str(v) for k, v in raw.items() if v}


_AUTOPILOT_SKIP_TOOLS = frozenset({"prepare_run", "submit_job", "run_downstream"})
_AUTOPILOT_SKIP_STAGES = frozenset({
    "prepare_run", "caller", "motif", "motif_import", "evaluate", "mpbs_peak",
})


def _recorded_prep_steps(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Steps already stored on the plan. Execution uses this list unchanged."""
    prepared = plan.get("preparation")
    if not isinstance(prepared, dict):
        return []
    recorded = prepared.get("steps")
    if not isinstance(recorded, list) or not recorded:
        return []
    steps: list[dict[str, Any]] = []
    for step in recorded:
        if not isinstance(step, dict):
            continue
        stage = str(step.get("mcp_stage") or step.get("stage") or "")
        tool = str(step.get("mcp_tool") or step.get("tool") or "")
        if not stage:
            continue
        steps.append({
            "order": int(step.get("order") or len(steps) + 1),
            "mcp_stage": stage,
            "mcp_tool": tool or "run_prep",
            "notes": str(step.get("notes") or ""),
            "outputs": step.get("outputs") or "",
        })
    return steps


def _prep_chain_steps(plan: dict[str, Any], user_inputs: dict[str, Any]) -> list[dict[str, Any]]:
    recorded = _recorded_prep_steps(plan)
    if recorded:
        return recorded
    paths = _paths(user_inputs)
    ik = infer_input_kind(
        bam=paths.get("bam"),
        fragments=paths.get("fragments"),
        fastq_r1=paths.get("fastq_r1"),
    )
    chain = build_prep_chain_plan(
        assay=plan.get("assay"),
        caller=plan.get("caller"),
        input_kind=ik,
        downsample_pct=int(user_inputs.get("downsample_pct") or 100),
        downsample_seed=int(user_inputs.get("downsample_seed") or 0),
        paired_scatac=user_inputs.get("paired_scatac"),
    )
    assay_norm = normalize_assay(str(plan.get("assay") or ""))
    steps: list[dict[str, Any]] = []
    for step in chain.get("steps") or []:
        if step.get("mcp_tool") in _AUTOPILOT_SKIP_TOOLS:
            continue
        if step.get("mcp_stage") in _AUTOPILOT_SKIP_STAGES:
            continue
        stage_name = str(step.get("mcp_stage") or "")
        if stage_name in ("peaks", "peaks_optional") and paths.get("peaks"):
            continue
        if stage_name == "pseudocutsite" and ik == "aligned_bam":
            if assay_norm not in ("deaminase", "pseudo-cutsite"):
                continue
        if stage_name == "deaminase_prep" and not paths.get("fastq_r1"):
            continue
        steps.append(step)
    return steps


def initial_workflow_state(user_inputs: dict[str, Any]) -> dict[str, str]:
    paths = _paths(user_inputs)
    state: dict[str, str] = {}
    for key in ("bam", "peaks", "fragments", "fastq_r1", "fastq_r2", "bedpe", "chip_bed",
                "footprint_bed", "calling_track", "barcodes", "barcode_map", "ann_table"):
        if paths.get(key):
            state[key] = paths[key]
    return state


def restore_session(manifest: dict[str, Any]) -> None:
    """Continue a supervisor from its manifest.

    Older manifests are copied into ``user_inputs``. The retired ledger is not
    installed as live session state.
    """
    plan = dict(manifest.get("request_plan") or {})
    copied = user_inputs_from_manifest(manifest)
    if copied:
        plan["user_inputs"] = copied
    inject_plan_for_autopilot(plan, open_plan=bool(plan.get("open")))


def _run_dir_name(cfg: Config, out_name: str) -> str:
    """Caller and downstream outputs live under ``runs/units``, like prep tools."""
    from .workspace_roots import run_unit_dir

    return run_unit_dir(str(cfg.runs_root or ""), out_name)


def _submit_and_wait(
    ex: Executor,
    manifest: dict[str, Any],
    log_path: str,
    label: str,
    res: dict[str, Any],
    *,
    append_log,
    wait_for_job,
) -> dict[str, Any]:
    if not res.get("ok"):
        return res
    job_id = res.get("job_id")
    run_dir = res.get("run_dir")
    if not job_id:
        return res
    append_log(ex, log_path, f"{label} job_id={job_id}")
    poll = int(manifest.get("poll_interval_sec") or 120)
    max_wait = int(manifest.get("max_wait_sec") or 168 * 3600)
    waited = wait_for_job(ex, str(job_id), str(run_dir) if run_dir else None,
                          poll_interval_sec=poll, max_wait_sec=max_wait)
    merged = {**res, "wait": waited}
    code = str(waited.get("exit_code") or "").strip()
    if code:
        merged["exit_code"] = code
    if waited.get("ok"):
        return merged
    if not str(merged.get("error") or "").strip():
        detail = str(waited.get("detail") or waited.get("error") or "").strip()
        merged["error"] = detail or (
            f"exit code {code}" if code else f"job ended in {waited.get('state') or 'unknown'}"
        )
    return {**merged, "ok": False}


def pseudobulk_cell_types(
    user_inputs: dict[str, Any],
    confirms: dict[str, Any] | None,
) -> tuple[str | None, str | None]:
    """cell_types for by-celltype, or a fail-closed error.

    ``None`` means the prep call does not receive cell_types. A missing
    by-celltype list is not turned into ``all``.
    """
    from .execution_units import normalize_cell_types

    mode = str(user_inputs.get("scatac_mode") or "library").strip().lower().replace("_", "-")
    if mode != "by-celltype":
        return None, None
    if user_inputs.get("cell_types") is not None:
        names, error = normalize_cell_types(user_inputs.get("cell_types"))
        if error:
            return None, error
        if names:
            return ",".join(names), None
    if (confirms or {}).get("confirm_cell_types") is True:
        return "all", None
    return None, "by-celltype requires cell_types; refusing to run every cell type"


def run_prep_chain_phase(
    cfg: Config,
    ex: Executor,
    manifest: dict[str, Any],
    log_path: str,
    *,
    append_log,
    wait_for_job,
    submit: bool = True,
) -> dict[str, Any]:
    from .server import (
        run_bedpe_pseudobulk,
        run_deaminase_prep,
        run_downsample,
        run_peak_calling,
        run_pseudocutsite,
        run_scatac_pseudobulk,
    )

    plan = manifest.get("request_plan") or {}
    user_inputs = user_inputs_from_manifest(manifest)
    ac = tool_confirms_from_manifest(manifest)
    frozen = manifest.get("frozen_config") or {}
    paths = frozen.get("paths") or _paths(user_inputs)
    steps = _prep_chain_steps(plan, user_inputs)
    if not steps:
        return {"ok": True, "skipped": True, "reason": "no prep chain steps"}
    state = initial_workflow_state(user_inputs)
    base = str(manifest.get("out_name") or "run")
    jobs: list[dict[str, Any]] = []

    for step in steps:
        stage = str(step.get("mcp_stage") or "")
        tool = str(step.get("mcp_tool") or "")
        order = int(step.get("order") or 0)
        prep_out = f"{base}_prep_{order:02d}_{stage}"

        if stage in ("peaks_optional", "peaks") and state.get("peaks"):
            append_log(ex, log_path, f"prep skip {stage} (peaks supplied)")
            continue
        if tool == "plan_peaks_source" and state.get("peaks"):
            continue

        append_log(ex, log_path, f"prep chain {stage} tool={tool}")
        res: dict[str, Any]

        if stage in ("scatac_pseudobulk", "bedpe_pseudobulk"):
            if stage == "bedpe_pseudobulk":
                res = run_bedpe_pseudobulk(
                    bedpe=state.get("bedpe") or state.get("bam", ""),
                    out_name=prep_out,
                    ann_table=state.get("ann_table"),
                    mode=str(user_inputs.get("scatac_mode") or "library"),
                    assay=str(frozen.get("assay") or user_inputs.get("assay") or ""),
                    confirm_bam_layout=ac.get("confirm_bam_layout", True),
                    submit=submit,
                    ensure_image=True,
                )
                if res.get("bam"):
                    state["bam"] = res["bam"]
            else:
                cell_arg, cell_error = pseudobulk_cell_types(user_inputs, ac)
                if cell_error:
                    res = {"ok": False, "error": cell_error}
                else:
                    scatac_args: dict[str, Any] = {
                        "fragments": state.get("fragments") or "",
                        "out_name": prep_out,
                        "mode": str(user_inputs.get("scatac_mode") or "library"),
                        "barcodes": state.get("barcodes"),
                        "barcode_map": state.get("barcode_map"),
                        "call_peaks": bool(user_inputs.get("call_peaks")) or not state.get("peaks"),
                        "confirm_merge_all": ac.get("confirm_merge_all", True),
                        "confirm_cell_types": bool(ac.get("confirm_cell_types")),
                        "confirm_peaks_source": ac.get("confirm_peaks_source", True),
                        "confirm_bam_layout": ac.get("confirm_bam_layout", True),
                        "submit": submit,
                        "ensure_image": True,
                    }
                    raw_min = user_inputs.get("min_cells")
                    if raw_min not in (None, ""):
                        scatac_args["min_cells"] = int(raw_min)
                    chrom_sizes = str(user_inputs.get("chrom_sizes") or paths.get("chrom_sizes") or "").strip()
                    if chrom_sizes:
                        scatac_args["chrom_sizes"] = chrom_sizes
                    if cell_arg:
                        scatac_args["cell_types"] = cell_arg
                    res = run_scatac_pseudobulk(**scatac_args)
                if res.get("bam"):
                    state["bam"] = res["bam"]
                if res.get("peaks"):
                    state["peaks"] = res["peaks"]
        elif stage == "deaminase_prep":
            bwa_index = str(
                user_inputs.get("bwa_index") or paths.get("bwa_index")
                or getattr(cfg, "genome_fasta", "") or ""
            ).strip()
            res = run_deaminase_prep(
                fastq_r1=state.get("fastq_r1") or "",
                fastq_r2=state.get("fastq_r2") or "",
                out_name=prep_out,
                bwa_index=bwa_index or None,
                confirm_bam_layout=ac.get("confirm_bam_layout", True),
                submit=submit,
                ensure_image=True,
            )
            if res.get("bam"):
                state["bam"] = res["bam"]
        elif stage == "pseudocutsite":
            res = run_pseudocutsite(
                bam=state.get("bam") or "",
                out_name=prep_out,
                peaks=state.get("peaks"),
                peaks_source="supply" if state.get("peaks") else None,
                confirm_peaks_source=ac.get("confirm_peaks_source", True),
                confirm_bam_layout=ac.get("confirm_bam_layout", True),
                submit=submit,
                ensure_image=True,
            )
            if res.get("bam"):
                state["bam"] = res["bam"]
        elif stage == "downsample":
            res = run_downsample(
                bam=state.get("bam") or "",
                out_name=prep_out,
                pct=int(user_inputs.get("downsample_pct") or 100),
                seed=int(user_inputs.get("downsample_seed") or 0),
                submit=submit,
                ensure_image=True,
            )
            if res.get("bam"):
                state["bam"] = res["bam"]
        elif stage in ("peaks", "peaks_optional") or tool == "run_peak_calling":
            peak_assay = str(plan.get("assay") or "").strip()
            if not peak_assay:
                return {
                    "ok": False,
                    "error": "peak calling requires the plan assay; it is not assumed to be ATAC-seq",
                    "jobs": jobs,
                }
            res = run_peak_calling(
                bam=state.get("bam") or "",
                out_name=prep_out,
                assay=peak_assay,
                genome=plan.get("genome") or None,
                confirm_peak_calling=ac.get("confirm_peak_calling", True),
                submit=submit,
                ensure_image=True,
            )
            if res.get("peaks"):
                state["peaks"] = res["peaks"]
        else:
            return {
                "ok": False,
                "error": f"autopilot prep step not wired: stage={stage!r} tool={tool!r}",
                "jobs": jobs,
            }

        jobs.append({"step": step, **res})
        if not res.get("ok"):
            return {"ok": False, "jobs": jobs, **res}
        if res.get("job_id"):
            res = _submit_and_wait(
                ex, manifest, log_path, f"prep/{stage}", res,
                append_log=append_log, wait_for_job=wait_for_job,
            )
            jobs[-1] = {"step": step, **res}
            if not res.get("ok"):
                return {"ok": False, "jobs": jobs, **res}

    manifest["workflow_state"] = state
    return {"ok": True, "jobs": jobs, "workflow_state": state}


def _caller_input_readiness(
    cfg: Config,
    ex: Executor,
    *,
    caller: str,
    bam: str,
    peaks: str,
    fragments: str,
    fastq_r1: str,
    assay: str | None,
    genome: str | None,
) -> dict[str, Any]:
    """Re-check the caller's input format before prepare_run. Same gate as the preliminary check."""
    from .readiness import check_run_readiness
    from .registry import load_registry

    paths = [path for path in (bam, peaks, fragments, fastq_r1) if str(path).startswith("/")]
    path_states: dict[str, str] = {}
    exists: dict[str, bool] = {}
    if paths:
        for path, status in ex.probe_paths(paths).items():
            path_states[path] = status.state
            exists[path] = status.state == "present"
    return check_run_readiness(
        cfg,
        load_registry(cfg.registry_path),
        caller,
        bam=bam or None,
        peaks=peaks or None,
        fragments=fragments or None,
        fastq_r1=fastq_r1 or None,
        assay=assay,
        genome=genome,
        exists=exists,
        path_states=path_states,
        probe_images=False,
        phase="caller",
    )


def run_caller_phase(
    cfg: Config,
    ex: Executor,
    manifest: dict[str, Any],
    log_path: str,
    *,
    append_log,
    wait_for_job,
) -> dict[str, Any]:
    from .execution_entry import internal_science_required

    refused = internal_science_required("run_caller_phase")
    if refused:
        return refused
    from .server import prepare_run, submit_job

    plan = manifest.get("request_plan") or {}
    user_inputs = user_inputs_from_manifest(manifest)
    if plan.get("input_mode") == "evaluate_external_only":
        return {"ok": True, "skipped": True}
    ac = tool_confirms_from_manifest(manifest)
    frozen = manifest.get("frozen_config") or {}
    paths = frozen.get("paths") or _paths(user_inputs)
    state = manifest.get("workflow_state") or initial_workflow_state(user_inputs)
    state_paths = {**paths, **{k: v for k, v in state.items() if v}}
    caller = manifest.get("caller") or plan.get("caller") or frozen.get("caller")
    out_name = str(manifest.get("out_name") or "run")

    from .autopilot_config import required_tool_confirms

    phases = manifest.get("phases") or []
    need = required_tool_confirms(plan, user_inputs, phases)
    have = {k for k, v in ac.items() if v}
    gap = need - have
    if gap:
        return {
            "ok": False,
            "error": "frozen_config is missing gates the user should already have completed at confirm",
            "missing_confirms": sorted(gap),
        }

    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    if plan.get("frozen") or workflow.get("frozen") is True:
        from .workflow_gate import assess_declared_inputs

        gate = assess_declared_inputs(plan, "caller", None)
        if gate.get("action") != "RUN":
            return {
                "ok": False,
                "error": gate.get("action") or "BLOCKED",
                "submit": False,
                "executes": False,
                "reason": gate.get("reason") or "",
                "artifact": gate.get("artifact"),
            }
    append_log(ex, log_path, f"caller input check {caller}")
    readiness = _caller_input_readiness(
        cfg, ex,
        caller=str(caller),
        bam=state_paths.get("bam") or "",
        peaks=state_paths.get("peaks") or "",
        fragments=state_paths.get("fragments") or "",
        fastq_r1=state_paths.get("fastq_r1") or "",
        assay=frozen.get("assay") or plan.get("assay"),
        genome=frozen.get("genome") or plan.get("genome"),
    )
    if readiness.get("ok") is False:
        return {
            "ok": False,
            "error": "caller inputs are not ready after preprocessing",
            "readiness": readiness,
            "missing_required": readiness.get("missing_required"),
            "input_route": readiness.get("input_route"),
        }

    append_log(ex, log_path, f"caller prepare_run {caller}")
    prep = prepare_run(
        caller=str(caller),
        bam=state_paths.get("bam", ""),
        out_name=out_name,
        peaks=state_paths.get("peaks"),
        assay=frozen.get("assay") or plan.get("assay"),
        genome=frozen.get("genome") or plan.get("genome"),
        chip_bed=state_paths.get("chip_bed"),
        pre_shifted=frozen.get("pre_shifted"),
        scope_mode=frozen.get("scope_mode"),
        cell_line=frozen.get("cell_line"),
        tf_list=frozen.get("tf_list"),
        genome_mode=frozen.get("genome_mode"),
        chroms=frozen.get("chroms"),
        peaks_source=frozen.get("peaks_source")
        or ("supply" if state_paths.get("peaks") else None),
        bias_source=frozen.get("bias_source"),
        naked_bam=frozen.get("naked_bam"),
        method_config=frozen.get("method_config"),
        confirm_workdir=bool(ac.get("confirm_workdir")),
        skip_workdir_check=bool(ac.get("skip_workdir_check")),
        confirm_create_dirs=bool(ac.get("confirm_create_dirs")),
        confirm_shift=bool(ac.get("confirm_shift")),
        confirm_tf_scope=bool(ac.get("confirm_tf_scope")),
        confirm_genome_scope=bool(ac.get("confirm_genome_scope")),
        confirm_method_config=bool(ac.get("confirm_method_config")),
        confirm_peaks_source=bool(ac.get("confirm_peaks_source")),
        confirm_bias_strategy=bool(ac.get("confirm_bias_strategy")),
    )
    if not prep.get("ok"):
        return prep
    run_dir = prep.get("run_dir") or _run_dir_name(cfg, out_name)
    sub = submit_job(run_dir=run_dir, ensure_image=True)
    if not sub.get("ok"):
        return sub
    return _submit_and_wait(
        ex, manifest, log_path, "caller", sub,
        append_log=append_log, wait_for_job=wait_for_job,
    )


def run_downstream_phase(
    cfg: Config,
    ex: Executor,
    manifest: dict[str, Any],
    log_path: str,
    *,
    append_log,
    wait_for_job,
) -> dict[str, Any]:
    from .server import run_downstream, run_gwas

    plan = manifest.get("request_plan") or {}
    if plan.get("input_mode") == "evaluate_external_only":
        return {"ok": True, "skipped": True}
    stages = list(plan.get("stages") or [])
    caller = str(manifest.get("caller") or plan.get("caller") or "")
    out_name = str(manifest.get("out_name") or "run")
    user_inputs = user_inputs_from_manifest(manifest)
    paths = _paths(user_inputs)
    caller_dir = _run_dir_name(cfg, out_name)
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    if plan.get("frozen") or workflow.get("frozen") is True:
        from .task_plan import _ready_step_output

        footprint_bed = _ready_step_output(plan, "caller.footprints", None)
        if not footprint_bed:
            return {"ok": False, "error": "BLOCKED", "submit": False, "executes": False, "reason": "caller.footprints is not ready"}
    else:
        footprint_bed = f"{caller_dir}/footprints.bed"
    motif_out = f"{out_name}_motif"
    motif_dir = _run_dir_name(cfg, motif_out)
    jobs: list[dict[str, Any]] = []

    gwas_stages = {"finemapping", "ldsc", "gchromvar"}
    if gwas_stages & set(stages) and stages.count("ldsc") + stages.count("gchromvar") > 0:
        from .gwas_trait_scope import resolve_trait_scope

        trait_runs: list[tuple[str, str]] = []
        raw_ids = user_inputs.get("gwas_trait_ids") or []
        if raw_ids:
            scope = resolve_trait_scope(
                cfg,
                trait_ids=[str(t) for t in raw_ids],
                preset=user_inputs.get("gwas_trait_preset"),
                gwas_validation_root=user_inputs.get("gwas_validation_root"),
            )
            for row in scope.get("traits") or []:
                trait_runs.append((str(row["trait_id"]), str(row["sumstats_path"])))
        elif paths.get("sumstats"):
            trait_runs.append((str(user_inputs.get("trait_id") or "trait"), paths["sumstats"]))

        for trait_id, sumstats in trait_runs:
            run_label = out_name if len(trait_runs) == 1 else f"{out_name}_{trait_id}"
            append_log(ex, log_path, f"downstream run_gwas composite trait={trait_id}")
            gwas = run_gwas(
                footprint_bed=f"{motif_dir}/{SCORED_BED_NAME}",
                sumstats=sumstats,
                out_name=run_label,
                gwas_n=user_inputs.get("gwas_n"),
                trait_id=trait_id,
                peaks=paths.get("peaks"),
                pip_bed=paths.get("pip_bed"),
                footprint_dir=paths.get("footprint_dir"),
                submit=True,
                ensure_image=True,
            )
            jobs.append(gwas)
            if gwas.get("job_id"):
                gwas = _submit_and_wait(
                    ex, manifest, log_path, f"gwas_{trait_id}", gwas,
                    append_log=append_log, wait_for_job=wait_for_job,
                )
                jobs[-1] = gwas
            if not gwas.get("ok"):
                return {"ok": False, "jobs": jobs, **gwas}
        if trait_runs:
            stages = [s for s in stages if s not in gwas_stages]

    motif_kind = motif_stage_for_caller(caller) if caller else "motif"
    if "motif" in stages or "motif_import" in stages:
        stage = motif_kind
        append_log(ex, log_path, f"downstream {stage}")
        kwargs: dict[str, Any] = {
            "stage": stage,
            "out_name": motif_out,
            "submit": True,
            "ensure_image": True,
            "caller": caller,
        }
        kwargs["footprint_bed"] = footprint_bed
        kwargs["chip_bed"] = paths.get("chip_bed")
        kwargs["tf_list"] = user_inputs.get("tf_list")
        res = run_downstream(**kwargs)
        jobs.append(res)
        if not res.get("ok"):
            return {"ok": False, "jobs": jobs, **res}
        if res.get("job_id"):
            res = _submit_and_wait(
                ex, manifest, log_path, stage, res,
                append_log=append_log, wait_for_job=wait_for_job,
            )
            jobs[-1] = res
            if not res.get("ok"):
                return {"ok": False, "jobs": jobs, **res}

    for stage in ("evaluate", "mpbs_peak"):
        if stage not in stages:
            continue
        stage_out = f"{out_name}_{stage}"
        append_log(ex, log_path, f"downstream {stage}")
        kwargs: dict[str, Any] = {
            "stage": stage,
            "out_name": stage_out,
            "submit": True,
            "ensure_image": True,
            "caller": caller,
        }
        if stage == "evaluate":
            kwargs["footprint_bed"] = f"{motif_dir}/{SCORED_BED_NAME}"
            kwargs["annotations"] = f"{motif_dir}/{ANNOTATIONS_NAME}"
            kwargs["chip_bed"] = paths.get("chip_bed")
            kwargs["peaks"] = paths.get("peaks")
        elif stage == "mpbs_peak":
            kwargs["footprint_bed"] = footprint_bed
            kwargs["peaks"] = paths.get("peaks")
            kwargs["chip_bed"] = paths.get("chip_bed")
            kwargs["tf_list"] = user_inputs.get("tf_list")
        res = run_downstream(**kwargs)
        jobs.append(res)
        if not res.get("ok"):
            return {"ok": False, "jobs": jobs, **res}
        if res.get("job_id"):
            res = _submit_and_wait(
                ex, manifest, log_path, stage, res,
                append_log=append_log, wait_for_job=wait_for_job,
            )
            jobs[-1] = res
            if not res.get("ok"):
                return {"ok": False, "jobs": jobs, **res}
    return {"ok": True, "jobs": jobs}


def run_ledger_step(
    step_id: str,
    cfg: Config,
    ex: Executor,
    manifest: dict[str, Any],
    log_path: str,
    *,
    append_log,
    wait_for_job,
) -> dict[str, Any]:
    """Run one frozen-plan step through the existing stage functions.

    ``evaluate`` includes the MPBS sub-step. That sub-step is not a task.
    """
    from .execution_entry import internal_science_required

    refused = internal_science_required("run_ledger_step")
    if refused:
        return refused
    plan = dict(manifest.get("request_plan") or {})
    stages = [str(item) for item in (plan.get("stages") or [])]
    narrowed = manifest
    if step_id == "motif":
        chosen = [item for item in stages if item in {"motif", "motif_import"}] or ["motif"]
        narrowed = {**manifest, "request_plan": {**plan, "stages": chosen}}
        return run_downstream_phase(
            cfg, ex, narrowed, log_path, append_log=append_log, wait_for_job=wait_for_job,
        )
    if step_id == "evaluate":
        narrowed = {**manifest, "request_plan": {**plan, "stages": ["evaluate", "mpbs_peak"]}}
        return run_downstream_phase(
            cfg, ex, narrowed, log_path, append_log=append_log, wait_for_job=wait_for_job,
        )
    if step_id == "genetic":
        chosen = [item for item in stages if item in {"finemapping", "ldsc", "gchromvar"}]
        if not chosen:
            return {
                "ok": True,
                "skipped": True,
                "reason": "no ldsc, gchromvar, or finemapping stage was requested",
            }
        narrowed = {**manifest, "request_plan": {**plan, "stages": chosen}}
        return run_downstream_phase(
            cfg, ex, narrowed, log_path, append_log=append_log, wait_for_job=wait_for_job,
        )
    if step_id == "downstream":
        return run_downstream_phase(
            cfg, ex, manifest, log_path, append_log=append_log, wait_for_job=wait_for_job,
        )
    if step_id == "external_evaluate":
        return run_external_evaluate_phase(
            cfg, ex, manifest, log_path, append_log=append_log, wait_for_job=wait_for_job,
        )
    if step_id == "prep_chain":
        return run_prep_chain_phase(
            cfg, ex, manifest, log_path, append_log=append_log, wait_for_job=wait_for_job,
        )
    if step_id == "caller":
        return run_caller_phase(
            cfg, ex, manifest, log_path, append_log=append_log, wait_for_job=wait_for_job,
        )
    return {"ok": False, "error": f"unknown ledger step {step_id!r}", "exit_code": 1}


def run_external_evaluate_phase(
    cfg: Config,
    ex: Executor,
    manifest: dict[str, Any],
    log_path: str,
    *,
    append_log,
    wait_for_job,
) -> dict[str, Any]:
    from .server import run_downstream

    plan = manifest.get("request_plan") or {}
    user_inputs = user_inputs_from_manifest(manifest)
    paths = _paths(user_inputs)
    out_name = str(manifest.get("out_name") or "external_eval")
    footprint_bed = paths.get("footprint_bed") or paths.get("bam", "")
    if not footprint_bed:
        return {"ok": False, "error": "external evaluate needs user_inputs.paths.footprint_bed"}

    workflow = plan_external_evaluate_workflow(
        out_name=out_name,
        footprint_bed=footprint_bed,
        peaks=paths.get("peaks"),
        calling_track=paths.get("calling_track"),
        chip_bed=paths.get("chip_bed"),
        tf_list=user_inputs.get("tf_list"),
        metrics_axis=plan.get("metrics_axis") or user_inputs.get("metrics_axis") or "footprint_auprc",
        caller_alias=user_inputs.get("caller_alias") or "external",
        motif_stage=user_inputs.get("motif_stage"),
    )
    if not workflow.get("ok"):
        return workflow
    jobs: list[dict[str, Any]] = []
    scored_bed = footprint_bed
    ann_path = ""
    motif_outdir = ""

    for step in workflow.get("steps") or []:
        stage = step.get("stage")
        step_out = step.get("out_name") or f"{out_name}_{stage}"
        append_log(ex, log_path, f"external_evaluate {stage}")
        args = dict(step.get("args") or {})
        fb = args.get("footprint_bed") or footprint_bed
        if isinstance(fb, str) and fb.startswith("<"):
            fb = scored_bed
        annotations = args.get("annotations")
        if isinstance(annotations, str) and annotations.startswith("<"):
            annotations = ann_path or None
        res = run_downstream(
            stage=str(stage),
            out_name=str(step_out),
            footprint_bed=fb,
            chip_bed=args.get("chip_bed") or paths.get("chip_bed"),
            peaks=args.get("peaks") or paths.get("peaks"),
            tf_list=args.get("tf_list") or user_inputs.get("tf_list"),
            annotations=annotations,
            extra=args.get("extra"),
            submit=True,
            ensure_image=True,
        )
        jobs.append({"step": step, **res})
        if not res.get("ok"):
            return {"ok": False, "jobs": jobs, **res}
        if res.get("job_id"):
            res = _submit_and_wait(
                ex, manifest, log_path, str(stage), res,
                append_log=append_log, wait_for_job=wait_for_job,
            )
            jobs[-1] = {"step": step, **res}
            if not res.get("ok"):
                return {"ok": False, "jobs": jobs, **res}
        run_dir = res.get("run_dir") or _run_dir_name(cfg, str(step_out))
        if stage in ("motif", "motif_import"):
            motif_outdir = run_dir
            scored_bed = f"{motif_outdir}/{SCORED_BED_NAME}"
            ann_path = f"{motif_outdir}/{ANNOTATIONS_NAME}"
    return {"ok": True, "jobs": jobs, "workflow": workflow}

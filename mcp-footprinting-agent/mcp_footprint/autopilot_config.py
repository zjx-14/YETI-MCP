"""Freeze and validate runtime config before unattended execution.

All values the supervisor uses must be resolved during questionnaire / plan confirmation
(ledger table A, ``plan_workdir``, ``plan_cut_shift``, …) — not invented at run time.
"""

from __future__ import annotations

from typing import Any

from .gwas_trait_scope import resolve_trait_scope
from .prep_chain import infer_input_kind
from .question_ledger import _norm_assay
from .registry import normalize_assay
from .config import load_config

_MOTIF_SCOPE_CALLERS = frozenset({
    "TOBIAS", "PIQ", "FLR", "CENTIPEDE", "msCentipede", "BinDNase", "MILLIPEDE",
})


def _paths(user_inputs: dict[str, Any]) -> dict[str, str]:
    raw = user_inputs.get("paths") or {}
    return {str(k): str(v) for k, v in raw.items() if v}


def audit_autopilot_configuration(
    plan: dict[str, Any],
    user_inputs: dict[str, Any],
    phases: list[str],
) -> dict[str, Any]:
    """Check that every supervisor parameter is already decided with the user."""
    rows: list[dict[str, Any]] = []
    missing: list[str] = []

    def add(key: str, value: Any, status: str, fix: str) -> None:
        rows.append({"key": key, "value": value, "status": status, "fix": fix})
        if status == "missing":
            missing.append(key)

    if not user_inputs.get("autopilot_config_confirmed"):
        add(
            "autopilot_config_confirmed",
            False,
            "missing",
            "plan_autonomous_workflow(confirm_autonomous_config=True) after user reviews config_audit",
        )
    else:
        add("autopilot_config_confirmed", True, "ok", "confirmed")

    paths = _paths(user_inputs)
    data_source = plan.get("data_source")
    input_mode = plan.get("input_mode")
    assay = _norm_assay(user_inputs.get("assay") or plan.get("assay"))
    caller = plan.get("caller") or user_inputs.get("caller")

    if data_source == "user_paths" and input_mode == "call_with_registry":
        if not paths.get("bam") and not paths.get("fragments") and not paths.get("fastq_r1"):
            add("paths.input", None, "missing", "paths.bam or fragments or fastq_r1 in user inputs")
        else:
            add("paths.input", paths, "ok", "user_paths")

    if input_mode == "evaluate_external_only":
        if not paths.get("footprint_bed"):
            add("paths.footprint_bed", None, "missing", "paths.footprint_bed for external evaluate")
    elif "caller" in phases and input_mode == "call_with_registry":
        if not caller:
            add("caller", None, "missing", "recommend_caller → user confirms the caller on the plan")

    if assay in {"ATAC", "scATAC", "deaminase"} and input_mode == "call_with_registry":
        if user_inputs.get("pre_shifted") is None:
            add("pre_shifted", None, "missing", "plan_cut_shift → record pre_shifted on user inputs")
        else:
            add("pre_shifted", user_inputs.get("pre_shifted"), "ok", "Q14")

    if caller in _MOTIF_SCOPE_CALLERS and input_mode == "call_with_registry":
        if not (
            user_inputs.get("scope_mode")
            or user_inputs.get("cell_line")
            or user_inputs.get("tf_list")
            or user_inputs.get("confirm_tf_scope")
        ):
            add("tf_scope", None, "missing", "plan_tf_scope → scope_mode/cell_line/tf_list on user inputs")
        else:
            add("tf_scope", user_inputs.get("scope_mode") or user_inputs.get("cell_line"), "ok", "Q15")

    if input_mode == "call_with_registry" and caller:
        if not user_inputs.get("method_config_confirmed") and not user_inputs.get("method_config"):
            add(
                "method_config",
                None,
                "missing",
                "plan_method_config → user OK → method_config_confirmed=True on user inputs",
            )
        else:
            add("method_config", user_inputs.get("method_config") or "confirmed", "ok", "Q19")

        if not (
            user_inputs.get("genome_mode")
            or user_inputs.get("chroms")
            or user_inputs.get("confirm_genome_scope")
        ):
            add("genome_scope", None, "missing", "plan_genome_scope → genome_mode/chroms on user inputs")
        else:
            add(
                "genome_scope",
                user_inputs.get("genome_mode") or user_inputs.get("chroms"),
                "ok",
                "Q9b",
            )

    if not user_inputs.get("workdir_confirmed"):
        add("workdir", None, "missing", "plan_workdir(confirm_workdir=True) → workdir_confirmed on user inputs")
    else:
        add("workdir", user_inputs.get("runs_root") or True, "ok", "Q20")

    if assay == "scATAC" and "prep_chain" in phases:
        if not user_inputs.get("scatac_mode"):
            add("scatac_mode", None, "missing", "Q5b — set scatac_mode (library/by-celltype/merge-all)")
        else:
            add("scatac_mode", user_inputs.get("scatac_mode"), "ok", "Q5b")

    goal = plan.get("goal") or user_inputs.get("goal")
    stages_plan = plan.get("stages") or []
    if goal == "footprint_evaluate" or "evaluate" in stages_plan:
        if not paths.get("chip_bed") and not user_inputs.get("chip_bed") and not user_inputs.get("chip_source"):
            add("chip_bed", None, "missing", "Q11 — chip_bed or staged ChIP for evaluate")
        elif paths.get("chip_bed") or user_inputs.get("chip_bed"):
            add("chip_bed", paths.get("chip_bed") or user_inputs.get("chip_bed"), "ok", "Q11")

    gwas_stages = {"ldsc", "gchromvar", "finemapping"}
    needs_gwas = "gwas" in str(goal or "") or bool(gwas_stages & set(plan.get("stages") or []))
    if needs_gwas:
        trait_ids = user_inputs.get("gwas_trait_ids") or []
        has_scope = bool(trait_ids)
        if has_scope:
            cfg = load_config()
            try:
                scope = resolve_trait_scope(
                    cfg,
                    trait_ids=[str(t) for t in trait_ids],
                    preset=user_inputs.get("gwas_trait_preset"),
                    gwas_validation_root=user_inputs.get("gwas_validation_root"),
                )
            except ValueError as exc:
                add("gwas_trait_ids", trait_ids, "missing", str(exc))
                scope = None
            if scope:
                add(
                    "gwas_trait_scope",
                    f"{scope['count']} traits ({', '.join(scope['trait_ids'][:5])}"
                    f"{'…' if scope['count'] > 5 else ''})",
                    "ok" if user_inputs.get("gwas_trait_scope_confirmed") else "missing",
                    "plan_gwas_trait_scope(confirm_trait_scope=True) after user picks traits",
                )
                if not user_inputs.get("gwas_trait_scope_confirmed"):
                    add("gwas_trait_scope_confirmed", False, "missing", "plan_gwas_trait_scope(confirm_trait_scope=True)")
                if not scope.get("all_sumstats_present"):
                    add(
                        "gwas_sumstats_files",
                        scope.get("missing_sumstats"),
                        "missing",
                        "stage munged sumstats under gwas_validation_root/sumstats (cluster or fetch)",
                    )
                else:
                    add("gwas_sumstats_files", scope.get("sumstats_dir"), "ok", "Vuckovic subset files present")
        elif paths.get("sumstats"):
            add("sumstats", paths["sumstats"], "ok", "single-trait paths.sumstats")
            if not user_inputs.get("trait_id"):
                add("trait_id", None, "missing", "trait_id label for single-trait GWAS")
            else:
                add("trait_id", user_inputs.get("trait_id"), "ok", "single trait")
        else:
            add(
                "gwas_trait_scope",
                None,
                "missing",
                "plan_gwas_trait_scope(preset='quick4'|trait_ids=[...]) or paths.sumstats + trait_id",
            )
        if not user_inputs.get("gwas_n") and not paths.get("pip_bed"):
            add("gwas_n", None, "missing", "gwas_n for finemapping (408112 for Vuckovic)")

    add("phases", phases, "ok", "plan_autonomous_workflow")

    return {
        "ready": not missing,
        "missing": missing,
        "config_audit": rows,
        "next": (
            "Fill the missing items and confirm them with the user, then "
            "plan_autonomous_workflow(confirm_autonomous_config=True), then "
            "run_autonomous_workflow(confirm_autopilot=True)。"
            if missing
            else "The config is complete. After the user reviews config_audit, "
            "plan_autonomous_workflow(confirm_autonomous_config=True)。"
        ),
    }


def build_tool_confirms(user_inputs: dict[str, Any]) -> dict[str, bool]:
    """Map user_inputs fields the user already confirmed to prepare_run / prep confirm flags."""
    paths = _paths(user_inputs)
    out: dict[str, bool] = {}
    if user_inputs.get("workdir_confirmed"):
        out["confirm_workdir"] = True
        out["skip_workdir_check"] = True
        out["confirm_create_dirs"] = True
    if user_inputs.get("pre_shifted") is not None:
        out["confirm_shift"] = True
    if (
        user_inputs.get("scope_mode")
        or user_inputs.get("cell_line")
        or user_inputs.get("tf_list")
        or user_inputs.get("confirm_tf_scope")
    ):
        out["confirm_tf_scope"] = True
    if user_inputs.get("genome_mode") or user_inputs.get("chroms") or user_inputs.get("confirm_genome_scope"):
        out["confirm_genome_scope"] = True
    if user_inputs.get("peaks_source") or paths.get("peaks"):
        out["confirm_peaks_source"] = True
    if user_inputs.get("method_config") or user_inputs.get("method_config_confirmed"):
        out["confirm_method_config"] = True
    if user_inputs.get("bias_source") or user_inputs.get("bias_strategy"):
        out["confirm_bias_strategy"] = True
    if user_inputs.get("bam_layout"):
        out["confirm_bam_layout"] = True
    if user_inputs.get("scatac_mode") == "merge-all" and user_inputs.get("confirm_merge_all"):
        out["confirm_merge_all"] = True
    if user_inputs.get("confirm_cell_types") or user_inputs.get("cell_types"):
        out["confirm_cell_types"] = True
    if user_inputs.get("setup_confirmed"):
        out["confirm_setup"] = True
        out["confirm_pull"] = True
        out["confirm_download"] = True
    if user_inputs.get("confirm_peak_calling"):
        out["confirm_peak_calling"] = True
    return out


def freeze_autopilot_config(plan: dict[str, Any], user_inputs: dict[str, Any]) -> dict[str, Any]:
    """Snapshot passed to the supervisor — only user-agreed values."""
    paths = _paths(user_inputs)
    ik = infer_input_kind(
        bam=paths.get("bam"),
        fragments=paths.get("fragments"),
        fastq_r1=paths.get("fastq_r1"),
    )
    genome, genome_status, genome_conflict = _resolved_genome(plan, user_inputs)
    caller, caller_conflict = _same_or_one(plan, user_inputs, "caller")
    assay, assay_conflict = _same_or_one(plan, user_inputs, "assay")
    frozen = {
        "frozen_at": "manifest",
        "run_phase_confirmed": bool(plan.get("confirmed")),
        "autopilot_config_confirmed": bool(user_inputs.get("autopilot_config_confirmed")),
        "paths": paths,
        "input_kind": ik,
        "caller": caller or None,
        "assay": assay,
        "genome": genome,
        "genome_status": genome_status,
        "pre_shifted": user_inputs.get("pre_shifted"),
        "scope_mode": user_inputs.get("scope_mode"),
        "cell_line": user_inputs.get("cell_line"),
        "tf_list": user_inputs.get("tf_list"),
        "genome_mode": user_inputs.get("genome_mode"),
        "chroms": user_inputs.get("chroms"),
        "peaks_source": user_inputs.get("peaks_source"),
        "bias_source": user_inputs.get("bias_source"),
        "naked_bam": paths.get("naked_bam"),
        "scatac_mode": user_inputs.get("scatac_mode"),
        "downsample_pct": user_inputs.get("downsample_pct"),
        "downsample_seed": user_inputs.get("downsample_seed"),
        "metrics_axis": user_inputs.get("metrics_axis") or plan.get("metrics_axis"),
        "motif_stage": user_inputs.get("motif_stage"),
        "gwas_n": user_inputs.get("gwas_n"),
        "trait_id": user_inputs.get("trait_id"),
        "gwas_trait_ids": user_inputs.get("gwas_trait_ids"),
        "gwas_trait_preset": user_inputs.get("gwas_trait_preset"),
        "gwas_validation_root": user_inputs.get("gwas_validation_root"),
        "gwas_trait_scope_confirmed": user_inputs.get("gwas_trait_scope_confirmed"),
        "method_config": user_inputs.get("method_config"),
        "tool_confirms": build_tool_confirms(user_inputs),
    }
    if user_inputs.get("cell_types") is not None:
        from .execution_units import normalize_cell_types

        names, _error = normalize_cell_types(user_inputs.get("cell_types"))
        frozen["cell_types"] = names if names is not None else user_inputs.get("cell_types")
    if genome_conflict:
        frozen["genome_conflict"] = genome_conflict
    if caller_conflict:
        frozen["caller_conflict"] = caller_conflict
    if assay_conflict:
        frozen["assay_conflict"] = assay_conflict
    return frozen


def _same_or_one(
    plan: dict[str, Any], user_inputs: dict[str, Any], key: str,
) -> tuple[str, dict[str, str] | None]:
    """Keep one confirmed value. Two different values are a conflict, not a fallback."""
    plan_value = str(plan.get(key) or "").strip()
    user_value = str(user_inputs.get(key) or "").strip()
    if key == "assay":
        plan_value = normalize_assay(plan_value) if plan_value else ""
        user_value = normalize_assay(user_value) if user_value else ""
    if key == "caller":
        from .method_identity import canonical_method_id

        plan_value = canonical_method_id(plan_value) or plan_value
        user_value = canonical_method_id(user_value) or user_value
    if plan_value and user_value and plan_value != user_value:
        return "", {"plan": plan_value, "user": user_value}
    return plan_value or user_value, None


def _resolved_genome(plan: dict[str, Any], user_inputs: dict[str, Any]) -> tuple[str | None, str, dict[str, str] | None]:
    """User and plan assemblies share one alias table. A disagreement is not a default."""
    from .genome_refs import explicit_genome_build

    plan_token = str(plan.get("genome") or "").strip()
    user_token = str(user_inputs.get("genome") or "").strip()
    plan_build = explicit_genome_build(plan_token) if plan_token else None
    user_build = explicit_genome_build(user_token) if user_token else None
    conflict = None
    if (plan_token and plan_build is None) or (user_token and user_build is None):
        conflict = {"plan": plan_token, "user": user_token, "reason": "unresolved"}
    elif plan_build and user_build and plan_build != user_build:
        conflict = {"plan": plan_build, "user": user_build, "reason": "conflict"}
    if conflict:
        return None, conflict["reason"], conflict
    chosen = plan_build or user_build
    return chosen, "confirmed" if chosen else "unresolved", None


def required_tool_confirms(plan: dict[str, Any], user_inputs: dict[str, Any], phases: list[str]) -> set[str]:
    """confirm_* flags the supervisor must have in frozen tool_confirms."""
    needed: set[str] = set()
    if user_inputs.get("workdir_confirmed"):
        needed.add("confirm_workdir")
    input_mode = plan.get("input_mode")
    assay = _norm_assay(user_inputs.get("assay") or plan.get("assay"))
    if input_mode == "call_with_registry" and assay in {"ATAC", "scATAC", "deaminase"}:
        needed.add("confirm_shift")
    caller = plan.get("caller") or user_inputs.get("caller")
    if caller in _MOTIF_SCOPE_CALLERS:
        needed.add("confirm_tf_scope")
    if input_mode == "call_with_registry" and caller:
        needed.add("confirm_genome_scope")
        needed.add("confirm_method_config")
    if "caller" in phases and user_inputs.get("method_config_confirmed"):
        needed.add("confirm_method_config")
    paths = _paths(user_inputs)
    if input_mode == "call_with_registry" and (paths.get("peaks") or user_inputs.get("peaks_source")):
        needed.add("confirm_peaks_source")
    if "setup" in phases and user_inputs.get("setup_confirmed"):
        needed.add("confirm_setup")
    return needed

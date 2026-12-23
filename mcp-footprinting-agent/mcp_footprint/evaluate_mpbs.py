"""Peak MPBS vs primary footprint evaluate."""

from __future__ import annotations

from typing import Any

# Registry caller name → pipeline runner slug (run_<slug>_benchmark.py).
# Mirrors pipelines/benchmark_mpbs/dispatch.TOOL_MPBS (+ hint_benchmark special case).
TOOL_MPBS: dict[str, tuple[str, str]] = {
    "DNase2TF": ("literature", "DNase2TF-z"),
    "Neph": ("literature", "Neph-FOS"),
    "Footprint-tools": ("literature", "Footprint-tools"),
    "ACCESS-ATAC": ("literature", "ACCESS-ATAC"),
    "CENTIPEDE": ("literature", "CENTIPEDE"),
    "MILLIPEDE": ("literature", "MILLIPEDE"),
    "BinDNase": ("literature", "BinDNase"),
    "PIQ": ("literature", "PIQ"),
    "FLR": ("literature", "FLR"),
    "TOBIAS": ("literature", "TOBIAS"),
    "msCentipede": ("literature", "msCentipede"),
    "TraceBIND": ("literature", "TraceBIND"),
    "peaks-FIMO": ("literature", "peaks-FIMO"),
    "Wellington": ("track", "Wellington"),
    "ChromBPNet": ("track", "ChromBPNet"),
    "scPrinter": ("track", "scPrinter-seq2PRINT"),
    "scPrinter-seq2PRINT": ("track", "scPrinter-seq2PRINT"),
}

EVALUATE_VS_MPBS: dict[str, Any] = {
    "primary_evaluate": {
        "name": "Footprint AUPRC (primary benchmark axis)",
        "mcp_stage": "evaluate",
        "mcp_tool": "run_downstream(stage='evaluate')",
        "artifact": "metrics.json",
        "unit_path": "<work_dir>/evaluate/metrics.json",
        "ranking_unit": "Footprint intervals (motif stage footprints_scored.bed or caller BED)",
        "labels": "ChIP ground truth (FIMO∩ChIP reference set used by benchmark evaluate)",
        "scores": "Caller footprint strength on each ranked footprint interval",
        "paper_role": "Primary eight-metric composite cohort ranking",
    },
    "secondary_mpbs_peak": {
        "name": "Peak MPBS AUPRC (Hu-style secondary metric)",
        "mcp_stage": "mpbs_peak",
        "mcp_tool": "run_downstream(stage='mpbs_peak')",
        "artifact": "mpbs_peak/metrics.json",
        "unit_path": "<work_dir>/evaluate/mpbs_peak/metrics.json",
        "ranking_unit": "Each FIMO motif site overlapping sample peaks (MPBSs)",
        "labels": "ChIP bound at that motif site (same TF panel)",
        "scores": "Method-native track or site table at the MPBS coordinate "
        "(not footprint-BED ranking, not legacy RGT-HINT BAM TC)",
        "paper_role": "Secondary comparison; read mpbs_vs_evaluate_compare.tsv",
    },
    "do_not_confuse": [
        "MCP evaluate ranks footprint intervals. Peak MPBS ranks FIMO sites inside peaks and is a separate stage.",
        "Legacy evaluate_gt_cache/mpbs_auprc_hint_tc (raw BAM cut TC) is deprecated — do not merge.",
        "Peak MPBS is optional alongside footprint evaluate; enable it when the user wants both axes.",
    ],
    "why_not_mcp_container": {
        "summary": (
            "When metrics.json is missing, run_downstream(stage='mpbs_peak') builds it from "
            "peaks, the FIMO tree, ChIP labels, and this run's footprint BED."
        ),
        "reasons": [
            "The site universe is FIMO motif sites that overlap the sample peaks, not footprint intervals.",
            "Each site is labeled by ChIP overlap for that TF and scored from the footprint BED.",
            "An existing metrics.json with status ok is kept.",
        ],
        "mcp_today": {
            "footprint_auprc": "run_downstream(evaluate) or benchmark_caller(run_evaluate=True)",
            "mpbs_peak": "run_downstream(stage='mpbs_peak', peaks, footprint_bed, chip_bed, tf_list)",
        },
        "mcp_generic": (
            "run_downstream(mpbs_peak) uses drivers/mpbs/run_mpbs_peak.py — auto track discovery "
            "or footprint BED fallback. RGT-HINT with calling_signal.wig is scored as RGT-HINT-MPBS-TC."
        ),
        "batch_compare_note": (
            "For numbers comparable to mpbs_vs_evaluate_compare.tsv, run "
            "run_downstream(stage='mpbs_peak') on the same footprint run."
        ),
    },
}


def resolve_mpbs_backend(caller: str | None) -> dict[str, Any]:
    """Map registry caller to peak MPBS backend (MCP container vs Slurm batch)."""
    name = (caller or "").strip()
    if not name:
        return {"ok": False, "error": "caller required"}
    from .method_identity import canonical_method_id

    if canonical_method_id(name) == "HINT" or name.upper() == "HINT" or name.lower() == "hint":
        return {
            "ok": True,
            "caller": "HINT",
            "backend": "hint_mpbs_tc",
            "method_label": "RGT-HINT-MPBS-TC",
            "mcp_path": "run_downstream(mpbs_peak) with calling_signal.wig in run dir",
            "hpc_path": "Slurm batch mpbs_tc phase (calling_signal.wig → peak MPBS)",
        }
    spec = TOOL_MPBS.get(name)
    if not spec:
        for key, val in TOOL_MPBS.items():
            if key.lower() == name.lower():
                spec = val
                name = key
                break
    if not spec:
        return {
            "ok": True,
            "caller": name,
            "backend": "generic",
            "method_label": name,
            "mcp_path": "run_downstream(mpbs_peak) generic scorer",
            "hpc_path": None,
            "note": "No TOOL_MPBS entry — MCP generic only.",
        }
    backend, method = spec
    hpc_script = "mpbs_peak_literature.py" if backend == "literature" else "mpbs_track_peak.py"
    return {
        "ok": True,
        "caller": name,
        "backend": backend,
        "method_label": method,
        "mcp_path": f"run_downstream(mpbs_peak) (approximate for {method})",
        "hpc_path": f"Slurm batch MPBS ({hpc_script}, method={method!r})",
    }


# Agent must ask when user opts into evaluate (before ChIP source / submit).
EVALUATE_METRIC_CHOICES: dict[str, dict[str, Any]] = {
    "footprint_auprc": {
        "label_zh": "Footprint AUPRC only (primary benchmark axis)",
        "label_en": "Footprint AUPRC only (primary benchmark axis)",
        "mcp": "run_downstream(evaluate) or benchmark_caller run_evaluate",
        "hpc_artifacts": ["evaluate/metrics.json"],
        "hpc_mpbs_peak_enabled": False,
    },
    "mpbs_peak": {
        "label_zh": "Peak MPBS only (secondary Hu-style metric)",
        "label_en": "Peak MPBS only (secondary Hu-style metric)",
        "mcp": "run_downstream(stage='mpbs_peak') builds metrics.json when it is missing",
        "hpc_artifacts": ["evaluate/mpbs_peak/metrics.json"],
        "hpc_mpbs_peak_enabled": True,
        "hpc_skip_primary_evaluate": False,
        "note": "Primary evaluate still runs first on HPC today; read only mpbs_peak/metrics.json unless user disables primary in tool config.",
    },
    "both": {
        "label_zh": "Both footprint AUPRC and peak MPBS",
        "label_en": "Both footprint AUPRC and peak MPBS",
        "mcp": "run_downstream(evaluate) for footprint AUPRC and run_downstream(mpbs_peak) for peak MPBS",
        "hpc_artifacts": ["evaluate/metrics.json", "evaluate/mpbs_peak/metrics.json"],
        "hpc_mpbs_peak_enabled": True,
    },
}


_EVALUATE_CHOICE_GUIDANCE: dict[str, dict[str, str]] = {
    "footprint_auprc": {
        "explanation_zh": "Compute AUPRC of footprint intervals against TF ChIP. This is the primary-cohort benchmark. The output is evaluate/metrics.json.",
        "judgment_zh": "Choose this to compare with the published footprint benchmark. It does not score motif sites inside peaks.",
    },
    "mpbs_peak": {
        "explanation_zh": "Compute a second AUPRC from footprint scores at FIMO sites inside peaks. The output is evaluate/mpbs_peak/metrics.json.",
        "judgment_zh": "Choose this when the question is whether motif sites inside peaks are supported by footprints. Peaks are required. This does not replace the primary AUPRC.",
    },
    "both": {
        "explanation_zh": "Compute both AUPRC values. The outputs stay in evaluate/metrics.json and evaluate/mpbs_peak/metrics.json.",
        "judgment_zh": "Choose this when both questions need an answer. The runtime is the sum of the two steps, not the same metric computed twice.",
    },
}


def explain_evaluate_vs_mpbs() -> dict[str, Any]:
    """Structured comparison for agents and users."""
    return {"ok": True, **EVALUATE_VS_MPBS}


def prompt_evaluate_metric_choice(*, runtime: str = "slurm") -> dict[str, Any]:
    """Return the question agents should ask when evaluate is being enabled.

    Args:
        runtime: ``slurm`` (batch jobs on the execution host) or ``mcp`` (one-shot container job).
    """
    rt = (runtime or "slurm").strip().lower()
    if rt not in ("slurm", "mcp"):
        rt = "slurm"
    options = []
    for key, spec in EVALUATE_METRIC_CHOICES.items():
        options.append({"id": key, **spec, **_EVALUATE_CHOICE_GUIDANCE[key]})
    return {
        "ok": True,
        "runtime": rt,
        "must_ask_before_evaluate": True,
        "question_zh": (
            "Which evaluate metric do you need? Footprint AUPRC, peak MPBS, or both?"
        ),
        "question_en": (
            "Which evaluate metric do you need? Footprint AUPRC, peak MPBS, or both?"
        ),
        "options": options,
        "q_table_field": "evaluate.metrics_axis",
        "allowed_values": list(EVALUATE_METRIC_CHOICES.keys()),
        "default_if_unclear": None,
        "present": (
            "Show question_en and every option's label_en, explanation_zh, and judgment_zh. The text is English. Do not omit the judgment and do not pre-select an option."
        ),
        "judgment_zh": (
            "The two AUPRC values rank different objects and write different paths. One does not replace the other. "
            "Ask this even when Q1 already chose evaluate. There is no default."
        ),
        "distinction": explain_evaluate_vs_mpbs(),
        "why_not_mcp_container": EVALUATE_VS_MPBS["why_not_mcp_container"],
    }


def resolve_metrics_axis_plan(metrics_axis: str) -> dict[str, Any]:
    """Map user choice to HPC toggles and MCP expectations."""
    key = (metrics_axis or "").strip().lower()
    if key not in EVALUATE_METRIC_CHOICES:
        return {
            "ok": False,
            "error": f"unknown metrics_axis '{metrics_axis}'",
            "allowed": list(EVALUATE_METRIC_CHOICES.keys()),
        }
    spec = EVALUATE_METRIC_CHOICES[key]
    return {
        "ok": True,
        "metrics_axis": key,
        "labels": {
            k: v
            for k, v in spec.items()
            if k not in ("hpc_artifacts", "hpc_mpbs_peak_enabled", "mcp")
        },
        "hpc": {
            "run_primary_evaluate": key in ("footprint_auprc", "both", "mpbs_peak"),
            "mpbs_peak_enabled": spec.get("hpc_mpbs_peak_enabled", False),
            "config_global": (
                "mpbs_peak_enabled = true"
                if spec.get("hpc_mpbs_peak_enabled")
                else "mpbs_peak_enabled = false (or per-tool mpbs_peak_enabled override)"
            ),
            "artifacts": spec.get("hpc_artifacts", []),
        },
        "mcp": {
            "can_run_footprint_auprc": key in ("footprint_auprc", "both"),
            "can_run_mpbs_peak_container": key in ("mpbs_peak", "both"),
            "note": spec.get("mcp"),
        },
    }


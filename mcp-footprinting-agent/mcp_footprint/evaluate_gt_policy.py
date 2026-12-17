"""Evaluate Reference Set GT routing from ``plan_evaluate_ground_truth`` output."""

from __future__ import annotations

from typing import Any

GT_SOURCE_COMPUTED = "computed_fimo_chip"
GT_SOURCE_ZENODO = "zenodo_reference_set"


def provenance_label(meta: dict[str, Any]) -> str:
    """Classify cache metadata without guessing missing fields."""
    if meta.get("imported_from") == GT_SOURCE_ZENODO:
        return GT_SOURCE_ZENODO
    if meta.get("gt_source") == GT_SOURCE_COMPUTED:
        return GT_SOURCE_COMPUTED
    return "legacy_or_unknown"


def route_evaluate_gt_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Map a planning-phase GT checklist to an agent action (no side effects)."""
    resolved = dict(plan.get("resolved") or {})
    inputs = dict(plan.get("inputs") or {})
    missing: list[str] = list(inputs.get("missing_resources") or [])
    for key in ("chip_bed", "fimo_root", "tf_list"):
        if not str(resolved.get(key) or "").strip() and key not in missing:
            missing.append(key)

    user_cache = dict(plan.get("user_cache") or {})
    if plan.get("source") == "user_cache_root" and user_cache.get("user_cache_ready"):
        return {
            "action": "user_cache_reuse",
            "tools": [],
            "missing": [],
            "note": "User cache_root; skip Zenodo and local rebuild.",
        }

    if user_cache.get("user_cache_provided") and not user_cache.get("user_cache_ready"):
        issues = user_cache.get("issues") or ["user_cache_invalid"]
        return {
            "action": "local_build",
            "tools": ["benchmark_caller", "run_downstream"],
            "missing": [],
            "note": f"User cache not ready ({', '.join(issues)}); offer recompute or import.",
        }

    if not plan.get("inputs_ready"):
        return {
            "action": "blocked",
            "tools": list(dict.fromkeys(
                ["check_run_readiness"]
                + list(inputs.get("prepare_hints") or [])
                + [
                    "ensure_references",
                    "plan_fimo_cache_staging",
                    "ensure_fimo",
                    "ensure_cell_tf_list",
                    "plan_chip_union_staging",
                ]
            )),
            "missing": missing,
            "note": "Resolve missing evaluate inputs before GT build.",
        }

    if not missing and plan.get("cache_ready"):
        tools = []
        if not plan.get("evaluate_gt_staging_confirmed"):
            tools.append("confirm_evaluate_gt_staging")
        return {
            "action": "ready_staged",
            "tools": tools,
            "missing": [],
            "note": "Imported or linked motif_region_bound cache matches inputs.",
        }

    if not missing:
        if plan.get("download_offered") and plan.get("missing_archives"):
            return {
                "action": "zenodo_staging",
                "tools": [
                    "stage_benchmark_reference_set",
                    "import_evaluate_reference_set_cache",
                    "confirm_evaluate_gt_staging",
                ],
                "missing": [],
                "note": "Optional published Reference Set; not required for local build.",
            }
        return {
            "action": "local_build",
            "tools": [
                "benchmark_caller",
                "run_downstream",
            ],
            "missing": [],
            "note": (
                "ChIP, FIMO tree, and TF list ready. "
                "Prebuild: benchmark_caller(pipeline_mode='build-gt-cache', "
                "pipeline_args=['--cell-line', '<cell>'], submit per policy). "
                "Or run_downstream(stage='evaluate', extra cache_root) for lazy cache."
            ),
        }

    return {
        "action": "blocked",
        "tools": [
            "check_run_readiness",
            "ensure_references",
            "plan_fimo_cache_staging",
            "ensure_fimo",
            "ensure_cell_tf_list",
            "plan_chip_union_staging",
        ],
        "missing": missing or ["inputs"],
        "note": "Resolve basic references and derived inputs before GT build.",
    }


# Independent GT build: benchmark_caller build-gt-cache is tied to benchmark dataset readiness;
# run_downstream(stage=evaluate) with chip_bed/fimo_root/tf_list/cache_root is the GT-only path.
GT_ONLY_BUILD_TOOL = "run_downstream"
GT_ONLY_BUILD_NOTE = (
    "evaluate stage lazy-builds motif_region_bound from resolved ChIP, FIMO, and TF list."
)
BENCHMARK_GT_PREBUILD_TOOL = "benchmark_caller"
BENCHMARK_GT_PREBUILD_REQUIRES = "ready benchmark dataset (bam/peaks) via benchmark_caller"
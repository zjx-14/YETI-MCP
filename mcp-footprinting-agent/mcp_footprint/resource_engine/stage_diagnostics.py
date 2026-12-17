"""Stage model calibration diagnostics (grouped validation, features, samples)."""

from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any, Callable

from .curve_fit import leave_one_depth_unit_out, leave_one_sample_direction
from .models_math import mae_mdape_bias
from .normalize import ExecutionRecord
from .stage_baseline_validation import baseline_loo_depth_constant, baseline_loo_sample_constant, enrich_historical_baseline
from .stage_fit import STAGE_CANDIDATES, fit_stage_combined_with_validation, _historical_baseline
from .stage_normalize import benchmark_stage_records
from .stage_workload import STAGE_PRIMARY_SCALE, _pos


def _feature_builder(stage_id: str, field: str, fn: Callable[[dict[str, Any]], float | None]) -> list[ExecutionRecord]:
    from .stage_profiles import STAGE_PROFILES
    import json
    from pathlib import Path

    list_keys = {
        "evaluate": "evaluate_runs",
        "ldsc": "ldsc_runs",
        "gchromvar": "gchromvar_runs",
        "mpbs_peak": "mpbs_runs",
        "finemapping": "finemapping_runs",
    }
    ref = json.loads(
        (Path(__file__).resolve().parents[2] / "data" / "runtime_reference.json").read_text(encoding="utf-8")
    )
    rows = ref.get(list_keys.get(stage_id, ""), [])
    profile = STAGE_PROFILES[stage_id]
    out: list[ExecutionRecord] = []
    for i, row in enumerate(rows):
        if str(row.get("status") or "ok").lower() not in {"ok", "success"}:
            continue
        sec = row.get("wall_sec")
        x = fn(row)
        if not sec or x is None:
            continue
        out.append(
            ExecutionRecord(
                run_id=f"diag|{stage_id}|{field}|{i}",
                caller="",
                assay=str(row.get("assay") or ""),
                profile_id=profile.workload_profile_id,
                sample_id=str(row.get("sample") or i),
                cell_line=row.get("cell_line"),
                input_format="stage",
                primary_scale=float(x),
                primary_unit=field,
                library_fraction=float(row["depth_pct"]) / 100 if row.get("depth_pct") else None,
                wall_hours=float(sec) / 3600.0,
                peak_mem_gb=0.0,
                status="ok",
                eligible_for_training=True,
                provenance={"diagnostic_field": field, **{k: row.get(k) for k in ("n_groups", "n_peaks", "n_sites", "depth_pct")}},
            )
        )
    return out


def diagnose_stage(stage_id: str) -> dict[str, Any]:
    """Full calibration report for one stage."""
    if stage_id not in STAGE_PRIMARY_SCALE and stage_id not in {"gchromvar"}:
        return {"stage_id": stage_id, "status": "no_primary_scale"}
    bench = benchmark_stage_records(stage_id) if stage_id in STAGE_PRIMARY_SCALE else []
    base = _historical_baseline(bench)
    base = enrich_historical_baseline(bench, base) if bench else base
    unit, _ = STAGE_PRIMARY_SCALE.get(stage_id, ("", lambda r: None))

    report: dict[str, Any] = {
        "stage_id": stage_id,
        "primary_workload_unit": unit,
        "n_eligible_records": len(bench),
        "n_independent_samples": len({r.sample_id for r in bench}),
        "workload_range": [min((r.primary_scale for r in bench), default=None), max((r.primary_scale for r in bench), default=None)],
        "runtime_hours_range": [
            min((r.wall_hours for r in bench), default=None),
            max((r.wall_hours for r in bench), default=None),
        ],
        "historical_baseline": base,
        "suspected_issues": [],
    }

    if not bench:
        report["suspected_issues"].append("no_eligible_benchmark_records")
        if stage_id == "gchromvar":
            report["suspected_issues"].append("n_groups=0 in runtime_reference; workload unavailable")
        return report

    scales = [r.primary_scale for r in bench]
    if len(set(scales)) <= 1:
        report["suspected_issues"].append("primary_workload_has_no_variance")

    median = statistics.median([r.wall_hours for r in bench])
    try:
        fit = fit_stage_combined_with_validation(
            bench,
            legacy_fn=lambda *_: median,
            baseline_loo_mdape=base.get("baseline_loo_depth_mdape"),
        )
    except (OverflowError, ValueError, KeyError):
        fit = {"ok": False, "reason": "fit_numeric_failure"}
    report["fitted_track_benchmark_only"] = fit if fit.get("ok") else {"ok": False, "reason": fit.get("reason")}
    if fit.get("ok"):
        comb = fit["combined"]
        loo = comb["loo_depth_unit"]
        report["fitted_loo_depth_mdape"] = loo.get("mdape")
        report["beats_baseline_loo_depth"] = (
            loo.get("mdape") is not None
            and base.get("baseline_loo_depth_mdape") is not None
            and loo["mdape"] < base["baseline_loo_depth_mdape"]
        )

    # Per-sample error on selected model
    if fit.get("ok"):
        sel = fit["combined"]["selected_candidate"]
        folds = [
            leave_one_sample_direction(bench, y_key="wall_hours", train_sample=s, candidate=sel)
            for s in sorted({r.sample_id for r in bench})
        ]
        report["held_out_sample_errors"] = [f for f in folds if f.get("n")]

    # Feature alternatives (diagnostic)
    alts: dict[str, Any] = {}
    if stage_id == "evaluate":
        for field, fn in [
            ("library_fraction", lambda r: float(r["depth_pct"]) / 100 if r.get("depth_pct") else None),
            ("n_groups", lambda r: _pos(r.get("n_groups"))),
            ("n_peaks", lambda r: _pos(r.get("n_peaks"))),
        ]:
            recs = _feature_builder("evaluate", field, fn)
            if len(recs) < 3:
                continue
            alts[field] = {
                "n": len(recs),
                "loo_depth_constant": baseline_loo_depth_constant(recs).get("mdape"),
                "loo_depth_linear": leave_one_depth_unit_out(recs, y_key="wall_hours", candidate="linear").get("mdape"),
            }
    if stage_id == "mpbs_peak":
        for field, fn in [
            ("n_sites", lambda r: _pos(r.get("n_sites"))),
            ("n_groups", lambda r: _pos(r.get("n_groups"))),
        ]:
            recs = _feature_builder("mpbs_peak", field, fn)
            if len(recs) < 3:
                continue
            alts[field] = {
                "n": len(recs),
                "loo_depth_constant": baseline_loo_depth_constant(recs).get("mdape"),
                "loo_depth_linear": leave_one_depth_unit_out(recs, y_key="wall_hours", candidate="linear").get("mdape"),
            }
    report["feature_alternatives"] = alts

    # Variability within sample
    by_sample: dict[str, list[float]] = defaultdict(list)
    for r in bench:
        by_sample[r.sample_id].append(r.wall_hours)
    repeat_cv = {
        sid: (statistics.pstdev(vals) / statistics.mean(vals) if len(vals) > 1 and statistics.mean(vals) > 0 else 0)
        for sid, vals in by_sample.items()
        if len(vals) > 1
    }
    report["repeat_execution_cv_by_sample"] = dict(sorted(repeat_cv.items(), key=lambda x: -x[1]))

    if base.get("baseline_mdape_in_sample") is not None and base.get("baseline_loo_depth_mdape") is not None:
        if base["baseline_mdape_in_sample"] < base["baseline_loo_depth_mdape"] * 0.5:
            report["suspected_issues"].append("in_sample_baseline_much_optimistic_vs_loo")

    if stage_id == "ldsc":
        report["suspected_issues"].append("n_groups=1 for all reference rows; cannot identify scale curve")
    return report


def all_stage_diagnostics() -> dict[str, Any]:
    stages = ("evaluate", "mpbs_peak", "ldsc", "gchromvar", "finemapping")
    return {
        "schema_version": 1,
        "validation_protocol": "loo_depth_unit primary; historical constant median uses same folds as fitted models",
        "stages": {sid: diagnose_stage(sid) for sid in stages},
    }
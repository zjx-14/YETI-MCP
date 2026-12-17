"""Train and validate per-(caller, profile, metric) models."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..catalog import BenchmarkCatalog, load_catalog
from ..resource_estimate import estimate_resources
from .models_math import (
    FitResult,
    fit_affine_log,
    fit_constant,
    fit_linear,
    fit_loglog,
    fit_median_interp,
)
from .normalize import ExecutionRecord, load_execution_records, training_record_path
from .predict import engine_mode
from .registry_store import model_key, registry_path, save_model_registry
from .validate import (
    legacy_mdape_at_fraction,
    leave_one_cell_line_out,
    leave_one_sample_out,
    residual_quantiles,
)


def _legacy_wall(catalog: BenchmarkCatalog, caller: str, assay: str, frac: float) -> float | None:
    est = estimate_resources(catalog, caller, assay, library_fraction=frac, cell_line=None)
    return est.get("wall_hours")


def _legacy_mem(catalog: BenchmarkCatalog, caller: str, assay: str, frac: float) -> float | None:
    est = estimate_resources(catalog, caller, assay, library_fraction=frac, cell_line=None)
    return est.get("peak_mem_gb")


def _candidate_fits(xs: list[float], ys: list[float], metric: str) -> list[tuple[str, Callable[[list[float], list[float]], FitResult | None]]]:
    distinct = len(set(xs))
    out: list[tuple[str, Callable[[list[float], list[float]], FitResult | None]]] = [
        ("constant", lambda tx, ty: fit_constant(ty)),
    ]
    if distinct >= 2:
        out.extend([
            ("linear", fit_linear),
            ("piecewise_linear", fit_median_interp),
        ])
    if distinct >= 2 and all(x > 0 for x in xs) and all(y > 0 for y in ys):
        out.append(("loglog", fit_loglog))
    if metric == "peak_memory" and distinct >= 2 and all(x > 0 for x in xs):
        out.append(("affine_log", fit_affine_log))
    return out


def train_group(
    records: list[ExecutionRecord],
    metric: str,
    *,
    catalog: BenchmarkCatalog,
) -> dict[str, Any] | None:
    y_key = "wall_hours" if metric == "wall_time" else "peak_mem_gb"
    if any(r.primary_scale is None for r in records):
        return {
            "applicability_status": "insufficient_data",
            "reason": "missing primary scale on some rows",
        }
    xs = [float(r.primary_scale) for r in records]
    ys = [float(getattr(r, y_key)) for r in records]
    samples = {r.group_id() for r in records}
    distinct = len(set(xs))
    if len(samples) < 2 or distinct < 2:
        return {
            "applicability_status": "insufficient_data",
            "reason": (
                f"need >=2 samples and >=2 scale points; got {len(samples)} samples, {distinct} scales"
            ),
        }

    legacy_fn = (
        (lambda c, a, f: _legacy_wall(catalog, c, a, f))
        if metric == "wall_time"
        else (lambda c, a, f: _legacy_mem(catalog, c, a, f))
    )
    legacy_mdape = legacy_mdape_at_fraction(records, y_key=y_key, legacy_fn=legacy_fn)

    best_entry: dict[str, Any] | None = None
    best_score = float("inf")
    for _name, fit_fn in _candidate_fits(xs, ys, metric):
        loo = leave_one_sample_out(records, y_key=y_key, fit_fn=fit_fn)
        if loo["n"] == 0:
            continue
        loco = leave_one_cell_line_out(records, y_key=y_key, fit_fn=fit_fn)
        score = float(loo["mdape"])
        if score > legacy_mdape * 1.05:
            continue
        if float(loo.get("underestimate_rate", 0)) > 0.35:
            continue
        if score >= best_score:
            continue
        full_fit = fit_fn(xs, ys)
        if full_fit is None:
            continue
        res_q = residual_quantiles(full_fit.family, full_fit.params, records, y_key)
        promoted = (
            score <= legacy_mdape * 1.01
            and float(loo.get("underestimate_rate", 1)) <= 0.25
            and int(loo["n"]) >= max(2, len(samples) // 2)
        )
        best_score = score
        best_entry = {
            "family": full_fit.family,
            "params": full_fit.params,
            "train_mae": full_fit.train_mae,
            "train_mdape": full_fit.train_mdape,
            "train_bias": full_fit.train_bias,
            "validation": {"loo_sample": loo, "loo_cell_line": loco},
            "legacy_baseline_mdape": legacy_mdape,
            "residual_quantiles": res_q,
            "promoted": promoted,
            "applicability_status": "validated" if promoted else "rejected",
            "scale_min": min(xs),
            "scale_max": max(xs),
            "n_training_records": len(records),
            "n_independent_samples": len(samples),
            "n_distinct_scale_points": distinct,
        }
    return best_entry


def train_all(
    *,
    tsv: Path | None = None,
    output: Path | None = None,
) -> dict[str, Any]:
    records, rejected = load_execution_records(tsv)
    cat_path = Path(__file__).resolve().parents[2] / "data" / "benchmark_catalog.json"
    catalog = load_catalog(cat_path)

    grouped: dict[tuple[str, str], list[ExecutionRecord]] = defaultdict(list)
    for rec in records:
        if rec.eligible_for_training:
            grouped[(rec.caller, rec.profile_id)].append(rec)

    models: dict[str, Any] = {}
    summary = []
    for (caller, profile_id), items in sorted(grouped.items()):
        for metric in ("wall_time", "peak_memory"):
            trained = train_group(items, metric, catalog=catalog)
            if trained is None:
                continue
            key = model_key(caller, profile_id, metric)
            trained.update({
                "caller": caller,
                "profile_id": profile_id,
                "resource_metric": metric,
                "model_version": 1,
                "trained_at": datetime.now(timezone.utc).isoformat(),
                "training_source": "method_resource_table_main_all_units.tsv",
            })
            models[key] = trained
            summary.append({
                "key": key,
                "family": trained.get("family"),
                "promoted": trained.get("promoted"),
                "status": trained.get("applicability_status"),
            })

    payload = {
        "schema_version": 1,
        "manifest": {
            "trained_at": datetime.now(timezone.utc).isoformat(),
            "training_tsv": str(tsv or training_record_path()),
            "n_models": len(models),
            "n_promoted": sum(1 for m in models.values() if m.get("promoted")),
            "engine_mode_env": "FOOTPRINT_RESOURCE_ENGINE_MODE",
            "shadow_mode_default": engine_mode(),
        },
        "models": models,
        "rejected_parse": len(rejected),
    }
    save_model_registry(payload, output)
    return {"ok": True, "registry": str(output or registry_path()), "summary": summary}
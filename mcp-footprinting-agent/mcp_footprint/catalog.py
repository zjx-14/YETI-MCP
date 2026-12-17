"""Baked benchmark tables used for constrained recommendation.

Loaded from data/benchmark_catalog.json. That file is compiled from the pipeline
result tables; this module does not know where those tables live.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .benchmark import normalize_depth
from .depth_match import curve_depth_unit as _curve_depth_unit
from .registry import assay_family

# Retired labels are resolved to the registry id before rows are selected.
# Rows stored under a retired label stay in the catalog file and are not
# averaged into the canonical method.


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    ordered = sorted(vals)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


@dataclass
class BenchmarkCatalog:
    path: str = ""
    detached: bool = False
    score_direction: dict[str, dict[str, str]] = field(default_factory=dict)
    composite: list[dict[str, Any]] = field(default_factory=list)
    evaluate: list[dict[str, Any]] = field(default_factory=list)
    resources: list[dict[str, Any]] = field(default_factory=list)
    method_overview: list[dict[str, Any]] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return bool(self.composite or self.evaluate or self.resources)

    def _match(self, rows: list[dict[str, Any]], caller: str, assay: str | None) -> list[dict[str, Any]]:
        from .method_identity import canonical_method_id

        canon = assay_family(assay) if assay else None
        names = {canonical_method_id(caller) or caller}
        out = []
        for row in rows:
            if row.get("caller") not in names:
                continue
            if canon and assay_family(row.get("assay", "")) != canon:
                continue
            out.append(row)
        return out

    def composite_for(self, caller: str, assay: str | None) -> list[dict[str, Any]]:
        return self._match(self.composite, caller, assay)

    def ran_at(self, caller: str, depth: str | None) -> bool | None:
        """True/False from the method-overview depth marks. None if the caller is absent."""
        from .method_identity import canonical_method_id

        canon = normalize_depth(depth) if depth else None
        caller = canonical_method_id(caller) or caller
        rows = [r for r in self.method_overview if r.get("caller") == caller]
        if not rows:
            return None
        if not canon:
            return any(any(r.get("depths", {}).values()) for r in rows)
        return any(bool(r.get("depths", {}).get(canon)) for r in rows)

    def requires_gpu(self, caller: str) -> bool:
        from .method_identity import canonical_method_id

        caller = canonical_method_id(caller) or caller
        return any(r.get("caller") == caller and r.get("gpu") for r in self.method_overview)

    def metrics(self, caller: str, assay: str | None, depth: str | None) -> dict[str, Any]:
        """Wall time and peak memory for job sizing.

        Recommendation does not rank on this method. ``benchmark_evidence``
        is the frozen composite benchmark record.
        """
        from .method_identity import canonical_method_id

        caller = canonical_method_id(caller) or caller
        canon_depth = normalize_depth(depth) if depth else None
        fig = self.composite_for(caller, assay)
        # Prefer the caller's own composite row over a shared alias.
        own = [r for r in fig if r.get("caller") == caller] or fig
        auprc_vals = [r["per_tf_auprc"] for r in own if isinstance(r.get("per_tf_auprc"), (int, float))]
        robust_vals = [r["robustness"] for r in own if isinstance(r.get("robustness"), (int, float))]
        eval_rows = [
            r for r in self._match(self.evaluate, caller, assay)
            if r.get("caller") == caller and r.get("status", "ok") == "ok"
        ]
        eval_auprc = [r["auprc_per_tf_median"] for r in eval_rows
                      if isinstance(r.get("auprc_per_tf_median"), (int, float))]
        res = self._match(self.resources, caller, assay)
        if canon_depth:
            at_depth = [r for r in res if normalize_depth(r.get("depth")) == canon_depth]
            if at_depth:
                res = at_depth
        hours = [r["wall_hours"] for r in res if isinstance(r.get("wall_hours"), (int, float))]
        mems = [r["peak_mem_gb"] for r in res if isinstance(r.get("peak_mem_gb"), (int, float))]
        if not hours:
            hours = [r["core_hours"] for r in own if isinstance(r.get("core_hours"), (int, float))]
        if not mems:
            mems = [r["core_mem_gb"] for r in own if isinstance(r.get("core_mem_gb"), (int, float))]
        auprc = _median(eval_auprc) if eval_auprc else _median(auprc_vals)
        return {
            "auprc": None if auprc is None else round(auprc, 4),
            "robustness": None if not robust_vals else round(_median(robust_vals), 4),
            "wall_hours": None if not hours else round(_median(hours), 4),
            "peak_mem_gb": None if not mems else round(_median(mems), 4),
            "accuracy_depth": "100pct" if auprc is not None else None,
            "resource_depth": canon_depth,
        }

    def benchmark_evidence(self, caller: str, assay: str | None, depth: str | None) -> dict[str, Any]:
        """Frozen composite columns plus recorded runtime and memory.

        Accuracy, Overall, Robustness, Scalability, and per-TF AUPRC come only
        from the benchmark composite table. Evaluate medians are not substituted
        for those columns. A specific depth uses the resource table at that
        depth and does not fall back to the composite-table core time. With no
        depth, core time and core memory from the composite table are the
        published runtime and memory.
        """
        from .method_identity import canonical_method_id

        caller = canonical_method_id(caller) or caller
        canon_depth = normalize_depth(depth) if depth else None
        fig = self.composite_for(caller, assay)
        own = [r for r in fig if r.get("caller") == caller]
        conflicts: list[str] = []

        def unanimous(key: str) -> float | None:
            vals = [r.get(key) for r in own if isinstance(r.get(key), (int, float))]
            if not vals:
                return None
            if any(abs(float(v) - float(vals[0])) > 1e-9 for v in vals):
                conflicts.append(key)
                return None
            return float(vals[0])

        overall = unanimous("overall")
        accuracy = unanimous("accuracy")
        per_tf_auprc = unanimous("per_tf_auprc")
        robustness = unanimous("robustness")
        scalability = unanimous("scalability")
        wall: float | None = None
        mem: float | None = None
        resource_source = None
        resource_alias = None
        if canon_depth:
            res = self._match(self.resources, caller, assay)
            at_depth = [r for r in res if normalize_depth(r.get("depth")) == canon_depth]
            if at_depth and caller not in {r.get("caller") for r in at_depth}:
                resource_alias = None
            hours = [r["wall_hours"] for r in at_depth if isinstance(r.get("wall_hours"), (int, float))]
            mems = [r["peak_mem_gb"] for r in at_depth if isinstance(r.get("peak_mem_gb"), (int, float))]
            wall = _median(hours)
            mem = _median(mems)
            if wall is not None or mem is not None:
                resource_source = "resource_table"
        else:
            wall = unanimous("core_hours")
            mem = unanimous("core_mem_gb")
            if wall is not None or mem is not None:
                resource_source = "benchmark_core"
        eval_rows = [
            r for r in self._match(self.evaluate, caller, assay)
            if r.get("caller") == caller and r.get("status", "ok") == "ok"
        ]
        f1_vals = [r["f1_per_tf"] for r in eval_rows if isinstance(r.get("f1_per_tf"), (int, float))]
        f1 = _median(f1_vals)
        ran = self.ran_at(caller, canon_depth)
        scientific = any(v is not None for v in (overall, accuracy, per_tf_auprc, robustness, scalability))
        overview_conflict = None
        if ran is False and (scientific or wall is not None or mem is not None):
            overview_conflict = (
                "method overview depth ticks are false, but frozen benchmark "
                "or resource rows exist"
            )
        return {
            "overall": overall,
            "accuracy": accuracy,
            "per_tf_auprc": per_tf_auprc,
            "robustness": robustness,
            "scalability": scalability,
            "wall_hours": None if wall is None else round(float(wall), 4),
            "peak_mem_gb": None if mem is None else round(float(mem), 4),
            "f1_per_tf": None if f1 is None else round(float(f1), 4),
            "f1_source": None if f1 is None else "evaluate",
            "resource_source": resource_source,
            "resource_depth": canon_depth or ("benchmark_core" if resource_source == "benchmark_core" else None),
            "resource_alias": resource_alias,
            "column_conflict": conflicts,
            "overview_ran": ran,
            "overview_conflict": overview_conflict,
            "has_scientific": scientific,
            "records": own[0].get("records") if len(own) == 1 else None,
        }

    def wall_by_depth(self, caller: str, assay: str | None) -> dict[str, float]:
        """Median recorded wall hours at each depth. Empty when this caller has no rows."""
        grouped: dict[str, list[float]] = {}
        for row in self._match(self.resources, caller, assay):
            depth = normalize_depth(str(row.get("depth") or "")) or ""
            hours = row.get("wall_hours")
            if not depth or not isinstance(hours, (int, float)):
                continue
            grouped.setdefault(depth, []).append(float(hours))
        return {depth: round(_median(vals) or 0.0, 4) for depth, vals in grouped.items()}

    def resource_curve(self, caller: str, assay: str | None,
                       cell_line: str | None = None) -> dict[str, Any]:
        """Recorded wall and peak memory at each depth.

        A requested cell line uses only samples whose names start with that
        cell line. If none do, the curve is empty: other cell lines are not
        substituted. With no cell line, the curve is every recorded sample
        at the assay. No host or CPU model is stored on these rows.
        """
        rows = self._match(self.resources, caller, assay)
        scope = "all_recorded_samples"
        if cell_line:
            rows = [
                row for row in rows
                if str(row.get("sample") or "").startswith(cell_line)
            ]
            scope = cell_line if rows else f"unmatched:{cell_line}"
        walls: dict[str, list[float]] = {}
        mems: dict[str, list[float]] = {}
        samples = sorted({str(row.get("sample") or "") for row in rows if row.get("sample")})
        for row in rows:
            depth = normalize_depth(str(row.get("depth") or "")) or ""
            if not depth:
                continue
            hours = row.get("wall_hours")
            mem = row.get("peak_mem_gb")
            if isinstance(hours, (int, float)):
                walls.setdefault(depth, []).append(float(hours))
            if isinstance(mem, (int, float)):
                mems.setdefault(depth, []).append(float(mem))

        def pack(grouped: dict[str, list[float]]) -> dict[str, dict[str, Any]]:
            packed = {}
            for depth, vals in grouped.items():
                packed[depth] = {
                    "median": _median(vals),
                    "min": min(vals),
                    "max": max(vals),
                    "n": len(vals),
                }
            return packed

        return {
            "scope": scope,
            "depth_unit": _curve_depth_unit(assay),
            "samples": samples,
            "expanded_pseudocutsite": any("pseudocutsite" in sample for sample in samples),
            "wall": pack(walls),
            "memory": pack(mems),
        }


def _cpu_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop GPU-only result rows. TraceBIND in this agent is the CPU caller."""
    kept = []
    for row in rows:
        name = str(row.get("caller") or row.get("method") or "")
        if "gpu" in name.lower():
            continue
        kept.append(row)
    return kept


def load_catalog(path: str | Path) -> BenchmarkCatalog:
    p = Path(path)
    if not p.is_file():
        return BenchmarkCatalog(path=str(p))
    data = json.loads(p.read_text(encoding="utf-8"))
    return BenchmarkCatalog(
        path=str(p),
        detached=bool(data.get("detached")),
        score_direction=data.get("score_direction") or {},
        composite=_cpu_rows(data.get("composite") or data.get("figure2") or []),
        evaluate=_cpu_rows(data.get("evaluate") or []),
        resources=_cpu_rows(data.get("resources") or []),
        method_overview=_cpu_rows(data.get("method_overview") or []),
    )

"""Load and query benchmark results that drive recommendations.

The benchmark file is data-driven so real results plug in without code changes.
Schema (data/benchmark_results.json):

    {
      "schema_version": 1,
      "metric_directions": {"auprc": "higher", "wall_hours": "lower", ...},
      "depth_buckets": ["100pct", "50pct", ...],
      "source": "placeholder" | "measured" | <free text>,
      "records": [
        {"caller": "HINT", "assay": "DNase-seq", "depth": "100pct",
         "metrics": {"auprc": 0.42, "robustness": 0.9, "wall_hours": 1.5, "peak_mem_gb": 30}},
        ...
      ]
    }

`source: placeholder` (or an empty `records` list) means the advisor MUST NOT
present the numbers as measured — it falls back to registry qualitative scoring.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .registry import normalize_assay

# Coarse depth label -> ordered bucket, so "low"/"high" map onto benchmark slices.
_DEPTH_ALIASES = {
    "full": "100pct", "high": "100pct", "100": "100pct", "100pct": "100pct",
    "50": "50pct", "50pct": "50pct", "medium": "50pct", "mid": "50pct",
    "25": "25pct", "25pct": "25pct",
    "low": "10pct", "10": "10pct", "10pct": "10pct",
    "5": "5pct", "5pct": "5pct", "very-low": "5pct", "shallow": "5pct",
}


def normalize_depth(depth: str | None) -> str | None:
    if depth is None:
        return None
    return _DEPTH_ALIASES.get(str(depth).strip().lower(), str(depth))


@dataclass
class BenchmarkData:
    source: str = "placeholder"
    metric_directions: dict[str, str] = field(default_factory=dict)
    records: list[dict[str, Any]] = field(default_factory=list)
    path: str = ""

    @property
    def is_measured(self) -> bool:
        """True when there are real records to rank by."""
        return bool(self.records) and self.source != "placeholder"

    def records_for(self, caller: str, assay: str | None, depth: str | None) -> list[dict[str, Any]]:
        """Records matching a caller, optionally filtered by assay and depth."""
        canon_assay = normalize_assay(assay) if assay else None
        canon_depth = normalize_depth(depth) if depth else None
        out = []
        for rec in self.records:
            if rec.get("caller", "").lower() != caller.lower():
                continue
            if canon_assay and normalize_assay(rec.get("assay", "")) != canon_assay:
                continue
            if canon_depth and normalize_depth(rec.get("depth")) != canon_depth:
                continue
            out.append(rec)
        return out

    def metric_value(self, caller: str, metric: str, *, assay: str | None,
                     depth: str | None) -> float | None:
        """Mean of `metric` over matching records, or None if unavailable."""
        vals = [
            r["metrics"][metric]
            for r in self.records_for(caller, assay, depth)
            if isinstance(r.get("metrics"), dict) and isinstance(r["metrics"].get(metric), (int, float))
        ]
        if not vals:
            return None
        return sum(vals) / len(vals)


def load_benchmark(local_path: str | Path, remote_text: str | None = None) -> BenchmarkData:
    """Load benchmark results from a local file, or from pre-fetched remote text."""
    data: dict[str, Any] = {}
    used_path = str(local_path)
    if remote_text is not None:
        data = json.loads(remote_text)
        used_path = "(remote)"
    else:
        p = Path(local_path)
        if p.is_file():
            data = json.loads(p.read_text())
    return BenchmarkData(
        source=data.get("source", "placeholder"),
        metric_directions=data.get("metric_directions", {}),
        records=data.get("records", []) or [],
        path=used_path,
    )

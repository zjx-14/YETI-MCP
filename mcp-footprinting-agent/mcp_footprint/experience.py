"""Method and parameter advice from the baked catalog.

The catalog is compiled once from pipeline result tables. Callers of this
module do not open that tree. Parameter values are the in-repo set that those
runs used. Depth selects the recorded time and memory, not a different parameter set.
"""

from __future__ import annotations

from typing import Any

from .catalog import BenchmarkCatalog

_NOTE = (
    "Integrated Score, Accuracy, Robustness, Scalability, and Per-TF footprint AUPRC are the frozen "
    "benchmark composite columns. Core time and Peak memory are the resource table at the requested "
    "depth, or the benchmark Core time and Peak memory when no depth is requested. "
    "The parameter values are the set used for those runs and stay the same at every depth. "
    "Pipeline result files are not opened."
)


def recorded(
    caller: str,
    assay: str | None,
    depth: str | None,
    catalog: BenchmarkCatalog | None,
) -> dict[str, Any]:
    if catalog is None or not catalog.available:
        return {
            "detached": True,
            "available": False,
            "metrics": None,
            "ran_at_depth": None,
            "note": "No baked catalog is loaded. Use the in-repo parameter defaults.",
        }
    return {
        "detached": True,
        "available": True,
        "source": catalog.path,
        "metrics": catalog.benchmark_evidence(caller, assay, depth),
        "ran_at_depth": catalog.ran_at(caller, depth),
        "note": _NOTE,
    }

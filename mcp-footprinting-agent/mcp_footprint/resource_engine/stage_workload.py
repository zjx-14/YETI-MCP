"""Stage workload variable semantics (units and sources)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .stage_profiles import STAGE_PROFILES


@dataclass(frozen=True)
class WorkloadVariableSpec:
    name: str
    unit: str
    source: str
    available_before_run: bool
    comparable_across_samples: bool


STAGE_WORKLOAD_SPECS: dict[str, tuple[WorkloadVariableSpec, ...]] = {
    "evaluate": (
        WorkloadVariableSpec(
            "library_fraction", "fraction", "depth_pct/100 from runtime_reference or est.library_fraction",
            True, True,
        ),
        WorkloadVariableSpec(
            "n_groups", "count", "evaluate run metadata (TF/cell-type groups)", True, True,
        ),
    ),
    "ldsc": (
        WorkloadVariableSpec("n_groups", "count", "LDSC annotation groups per run", True, True),
        WorkloadVariableSpec("library_fraction", "fraction", "depth_pct/100 when present", True, True),
    ),
    "gchromvar": (
        WorkloadVariableSpec("n_groups", "count", "g-chromVAR groups", True, True),
    ),
    "mpbs_peak": (
        WorkloadVariableSpec("n_groups", "count", "mpbs run n_groups", True, True),
        WorkloadVariableSpec("n_sites", "count", "mean sites per TF when groups missing", False, True),
    ),
    "finemapping": (
        WorkloadVariableSpec("n_loci", "count", "finemapping loci", True, False),
        WorkloadVariableSpec("n_snps", "count", "SNPs per locus (mean_snps)", True, False),
    ),
    "motif": (),
    "prep": (),
    "collect": (),
    "caller": (),
}


# Primary X for scaling fits per stage (benchmark reference rows).
STAGE_PRIMARY_SCALE: dict[str, tuple[str, Callable[[dict[str, Any]], float | None]]] = {
    "evaluate": (
        "library_fraction",
        lambda r: float(r["depth_pct"]) / 100.0 if r.get("depth_pct") is not None else None,
    ),
    "ldsc": ("n_groups", lambda r: _pos(r.get("n_groups"))),
    "gchromvar": ("n_groups", lambda r: _pos(r.get("n_groups"))),
    # Prefer n_sites (consistent unit); n_groups only when sites absent.
    "mpbs_peak": ("n_sites", lambda r: _pos(r.get("n_sites")) or _pos(r.get("n_groups"))),
    "finemapping": ("n_loci", lambda r: _pos(r.get("n_loci"))),
}


def _pos(v: Any) -> float | None:
    if v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def workload_from_estimate(stage_id: str, est: dict[str, Any]) -> tuple[float | None, str | None]:
    """Resolve primary workload for stage prediction from a pipeline estimate dict."""
    if stage_id == "evaluate":
        frac = est.get("library_fraction")
        if isinstance(frac, (int, float)) and float(frac) > 0:
            return float(frac), "library_fraction"
        depth = est.get("depth")
        if isinstance(depth, str) and depth.endswith("pct"):
            try:
                return float(depth.replace("pct", "")) / 100.0, "library_fraction"
            except ValueError:
                pass
    if stage_id == "mpbs_peak":
        ns = est.get("n_sites")
        if isinstance(ns, (int, float)) and float(ns) > 0:
            return float(ns), "n_sites"
        ng = est.get("n_groups")
        if isinstance(ng, (int, float)) and float(ng) > 0:
            return float(ng), "n_groups"
    if stage_id in {"ldsc", "gchromvar"}:
        nt = est.get("n_traits")
        if isinstance(nt, (int, float)) and float(nt) > 0:
            return float(nt), "n_traits"
        ng = est.get("n_groups")
        if isinstance(ng, (int, float)) and float(ng) > 0:
            return float(ng), "n_groups"
    if stage_id == "finemapping":
        nl = est.get("n_loci")
        if isinstance(nl, (int, float)) and float(nl) > 0:
            return float(nl), "n_loci"
    profile = STAGE_PROFILES.get(stage_id)
    return None, profile.workload_profile_id if profile else None
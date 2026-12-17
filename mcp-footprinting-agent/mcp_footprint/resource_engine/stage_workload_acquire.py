"""Acquire stage workload fields from run metadata (spec, library, scope)."""

from __future__ import annotations

from typing import Any

from ..depth_match import calibrate_depth

_NUMERIC_KEYS = (
    "library_fraction",
    "n_reads",
    "n_fragments",
    "n_barcodes",
    "n_groups",
    "n_tfs",
    "n_sites",
    "n_loci",
    "locus_snps",
    "n_traits",
    "n_annotations",
    "group_size",
    "n_peaks",
)


def _as_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def workload_metadata_from_run(
    *,
    spec: dict[str, Any] | None = None,
    library: dict[str, Any] | None = None,
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge observable workload fields; last authoritative source wins per key."""
    spec = spec or {}
    library = library or {}
    scope = scope or {}
    meta: dict[str, Any] = {"provenance": []}

    def take(src: str, blob: dict[str, Any]) -> None:
        for key in _NUMERIC_KEYS:
            val = _as_float(blob.get(key))
            if val is not None:
                meta[key] = val
                meta["provenance"].append(f"{src}.{key}")
        for key in ("depth", "assay", "cell_line", "sample", "caller"):
            if blob.get(key) not in (None, ""):
                meta[key] = blob[key]
                if key not in ("assay", "cell_line", "sample", "caller"):
                    meta["provenance"].append(f"{src}.{key}")

    take("library", library)
    take("spec", spec)
    take("scope", scope)

    # Evaluate groups often stored as n_tfs in progress/spec.
    nt = _as_float(meta.get("n_tfs"))
    if nt is not None and meta.get("n_groups") is None:
        meta["n_groups"] = nt
        meta["provenance"].append("derived.n_tfs_as_n_groups")

    assay = str(meta.get("assay") or library.get("assay") or spec.get("assay") or "")
    n_reads = _as_float(meta.get("n_reads"))
    depth = meta.get("depth")
    cell_line = meta.get("cell_line")
    if meta.get("library_fraction") is None and depth:
        if isinstance(depth, str) and depth.endswith("pct"):
            try:
                meta["library_fraction"] = float(depth.replace("pct", "")) / 100.0
                meta["provenance"].append("derived.depth_token")
            except ValueError:
                pass
    if meta.get("library_fraction") is None and n_reads is not None:
        cal = calibrate_depth(
            assay,
            n_reads=n_reads,
            cell_line=str(cell_line) if cell_line else None,
        )
        if cal.get("library_fraction"):
            meta["library_fraction"] = float(cal["library_fraction"])
            meta["provenance"].append("derived.calibrate_depth")

    meta["workload_complete"] = bool(
        meta.get("library_fraction")
        or meta.get("n_sites")
        or meta.get("n_groups")
        or meta.get("n_loci")
        or meta.get("n_traits")
    )
    return meta


def enrich_estimate_workload(est: dict[str, Any], meta: dict[str, Any] | None) -> dict[str, Any]:
    """Attach run workload metadata to pipeline estimate dict (non-destructive)."""
    if not meta:
        return est
    out = dict(est)
    for key in _NUMERIC_KEYS + ("depth", "cell_line", "sample"):
        if key in meta and out.get(key) is None:
            out[key] = meta[key]
    if meta.get("n_tfs") and out.get("n_groups") is None:
        out["n_groups"] = meta["n_tfs"]
    out["stage_workload_meta"] = {
        "provenance": meta.get("provenance"),
        "workload_complete": meta.get("workload_complete"),
    }
    return out
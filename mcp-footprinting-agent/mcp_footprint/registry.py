"""Load and query the footprint-caller registry (registry/tools.yaml)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

# Canonical assay aliases -> registry assay label.
_ASSAY_ALIASES = {
    "atac": "ATAC-seq",
    "atac-seq": "ATAC-seq",
    "atacseq": "ATAC-seq",
    "dnase": "DNase-seq",
    "dnase-seq": "DNase-seq",
    "dnaseseq": "DNase-seq",
    "scatac": "scATAC",
    "scatac-seq": "scATAC",
    "deaminase": "deaminase",
    "deaminase-based": "deaminase",
    "deaminase-based-assay": "deaminase",
    "deaminase-seq": "deaminase",
    "deaminaseseq": "deaminase",
    "ddda": "deaminase",
    "access": "deaminase",
    "access-atac": "deaminase",
    "accessatac": "deaminase",
    # A pseudo-cutsite track COMES FROM deaminase data, but it is not deaminase
    # data. Collapsing it here sent drivers the "deaminase" token, and assay.sh
    # then applied the +4/-5 Tn5 shift to coordinates that ARE the signal —
    # moving every edit site 4bp off the position the pseudocutsite stage had
    # just located. assay.sh handles "pseudo-cutsite" correctly on its own; the
    # collapse happened before it ever saw the label.
    #
    # For recommendation and registry membership the two are one assay:
    # assay_family() folds this token onto deaminase. The execution path must
    # keep the spelling, or assay.sh applies +4/-5 to coordinates that already
    # are the signal.
    "pseudo-cutsite": "pseudo-cutsite",
    "pseudocutsite": "pseudo-cutsite",
    "pseudo-cut-site": "pseudo-cutsite",
}


def normalize_assay(assay: str) -> str:
    """Map a user-supplied assay string to the registry's canonical label.

    ``pseudo-cutsite`` stays distinct here. It is the deaminase input adaptation
    (synthetic cut-site BAM), not a second assay. Drivers read that token to
    skip a second Tn5 shift. Use :func:`assay_family` for registry membership
    and benchmark rows.
    """
    key = (assay or "").strip().lower().replace("_", "-").replace(" ", "-")
    return _ASSAY_ALIASES.get(key, assay)


def assay_family(assay: str) -> str:
    """Assay for registry membership and benchmark lookup.

    Pseudocutsite is an adaptation of deaminase, the same kind of step as
    pseudobulk for scATAC. Folding it here does not rewrite the token passed
    to a driver.
    """
    canon = normalize_assay(assay)
    if canon == "pseudo-cutsite":
        return "deaminase"
    return canon


def load_registry(path: str | Path) -> dict[str, dict[str, Any]]:
    """Load the caller registry; returns {caller_name: attributes}."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Registry not found: {p}")
    data = yaml.safe_load(p.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Registry must be a mapping of caller -> attributes: {p}")
    return data


def get_caller(registry: dict[str, dict[str, Any]], name: str) -> dict[str, Any]:
    """Case-insensitive lookup of a caller by name or historical alias."""
    from .method_identity import canonical_method_id

    mapped = canonical_method_id(name)
    if mapped and mapped in registry:
        return registry[mapped]
    if name in registry:
        return registry[name]
    lower = name.strip().lower()
    for key, val in registry.items():
        if key.lower() == lower:
            return val
    raise KeyError(f"Unknown caller '{name}'. Known: {', '.join(sorted(registry))}")


def caller_requires_peaks(info: dict[str, Any] | None) -> bool:
    """True when registry inputs.required lists peaks (most footprint callers)."""
    if not info:
        return True
    inputs = info.get("inputs") or {}
    required = inputs.get("required") or []
    return "peaks" in required


def caller_supports(info: dict[str, Any], *, assay: str | None = None,
                    task: str = "footprinting", compute: str | None = None) -> bool:
    """Check whether a caller matches the given task/assay/compute constraints."""
    tasks = [t.lower() for t in info.get("task", [])]
    if task and task.lower() not in tasks:
        return False
    if assay:
        canon = assay_family(assay)
        assays = {assay_family(a) for a in info.get("assays", [])}
        if canon not in assays:
            return False
    if compute and info.get("compute", "cpu").lower() != compute.lower():
        return False
    return True

"""MACS2 peak-calling plan (upstream of prepare_run)."""

from __future__ import annotations

from typing import Any

from .genome_refs import canonical_genome_build, macs_genome_size
from .registry import normalize_assay

_TN5_ASSAYS = frozenset({"ATAC-seq", "scATAC", "deaminase", "pseudo-cutsite"})


_PEAK_ASSAYS = frozenset({"DNase-seq", "ATAC-seq", "scATAC", "deaminase", "pseudo-cutsite"})


def require_peak_assay(assay: str | None) -> tuple[str | None, dict[str, Any] | None]:
    """Canonical assay, or an error that does not assume ATAC-seq."""
    canon = normalize_assay(assay) if assay else ""
    if canon in _PEAK_ASSAYS:
        return canon, None
    if not canon:
        message = "assay is required. ATAC-seq was not assumed."
    else:
        message = (
            f"assay {assay!r} is not a supported peak-calling assay. "
            "ATAC-seq was not assumed."
        )
    return None, {
        "ok": False,
        "needs_confirmation": True,
        "confirmed": False,
        "error": message,
    }


def _macs_recipe(assay: str) -> dict[str, Any]:
    canon = normalize_assay(assay)
    if canon in _TN5_ASSAYS:
        return {
            "macs_args": "--nomodel --shift -100 --extsize 200",
            "qvalue": "0.05",
            "format_hint": "BAMPE when paired reads present, else BAM",
            "rationale": (
                "Tn5/deaminase libraries use the validated ACCESS/scATAC window "
                "(access_atac_benchmark / access_atac_prep)."
            ),
        }
    return {
        "macs_args": "--nomodel",
        "qvalue": "0.05",
        "format_hint": "BAMPE when paired reads present, else BAM",
        "rationale": "DNase: read 5' end is the cut — no Tn5 shift/extsize window.",
    }


def resolve_peak_genome(
    genome: str | None,
    genome_size: str | None,
    *,
    fallback: str | None = None,
) -> tuple[str, str]:
    """Return ``(assembly, MACS2 -g)``.

    ``genome_size`` wins when the caller set it. Otherwise human assemblies
    map to ``hs`` and mouse assemblies to ``mm``.
    """
    from .genome_refs import explicit_genome_build

    build = explicit_genome_build(genome) or explicit_genome_build(fallback)
    explicit = str(genome_size).strip() if genome_size and str(genome_size).strip() else ""
    if not build:
        return "", explicit
    return build, explicit or macs_genome_size(build)


def plan_peak_calling(
    *,
    bam: str,
    out_name: str,
    assay: str | None = None,
    runs_root: str = "{runs_root}",
    confirm_peak_calling: bool = False,
    genome: str | None = None,
    genome_size: str | None = None,
    qvalue: str | None = None,
    macs_args: str | None = None,
    chroms: str | None = None,
    max_regions: int | None = None,
) -> dict[str, Any]:
    """Preview a MACS2 peak-calling job before run_peak_calling submits it."""
    canon, refused = require_peak_assay(assay)
    if refused is not None:
        return refused
    assert canon is not None
    root = (runs_root or "{runs_root}").rstrip("/")
    run_dir = f"{root}/{out_name}"

    build, gsize = resolve_peak_genome(genome, genome_size)
    if not build:
        from .genome_refs import genome_clarification_needed

        return genome_clarification_needed()
    recipe = _macs_recipe(canon)
    recipe["genome"] = build
    recipe["genome_size"] = gsize
    if macs_args:
        recipe = {**recipe, "macs_args": macs_args, "rationale": "User override via macs_args."}
    if qvalue:
        recipe = {**recipe, "qvalue": str(qvalue)}

    outputs = {
        "peaks_narrowpeak": f"{run_dir}/peaks.narrowPeak",
        "peaks_bed": f"{run_dir}/peaks.bed",
        "macs_dir": f"{run_dir}/peaks/",
    }
    base: dict[str, Any] = {
        "stage": "peaks",
        "tool": "run_peak_calling",
        "bam": bam,
        "out_name": out_name,
        "run_dir": run_dir,
        "assay": canon,
        "macs2": recipe,
        "outputs": outputs,
        "container": "biotools (macs2 2.2.9.1)",
    }
    if max_regions:
        base["warnings"] = [
            f"max_regions={max_regions}: toy/smoke cap — not for benchmark reporting.",
        ]
    if chroms:
        base["chroms"] = chroms

    if not confirm_peak_calling:
        return {
            **base,
            "needs_confirmation": True,
            "confirmed": False,
            "questions": [
                "Submit MACS2 peak calling on this BAM? "
                "(Deaminase / ACCESS-ATAC benchmark default: assay='deaminase', "
                "then pass peaks.narrowPeak to prepare_run.)"
            ],
            "next": (
                "Show peak_calling_plan to the user, then run_peak_calling(..., "
                "confirm_peak_calling=True) or confirm_peaks_source=True after "
                "plan_peaks_source."
            ),
        }
    return {
        **base,
        "needs_confirmation": False,
        "confirmed": True,
        "next": f"Call run_peak_calling(bam=..., out_name={out_name!r}, assay=..., "
                f"confirm_peak_calling=True). Then prepare_run(peaks='{outputs['peaks_narrowpeak']}').",
    }

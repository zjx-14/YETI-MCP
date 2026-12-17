"""BED column-5 direction, learned from pipeline score kinds and then baked in.

Runtime does not open pipeline evaluate modules or result files. The five callers
that used to be marked unknown are recorded here from those sources:

- MILLIPEDE / BinDNase: model probability written into column 5 (higher is stronger)
- ACCESS-ATAC: ``neg_log10_pvalue``
- ChromBPNet: ``Fi-NeMo hit_coefficient`` (non-positive scores dropped)
- scPrinter: ``scprinter_print_multiscale`` (non-positive scores dropped)
"""

from __future__ import annotations

HIGHER_IS_STRONGER = "higher_is_stronger"

SCORE_DIRECTION: dict[str, dict[str, str]] = {
    "MILLIPEDE": {
        "direction": HIGHER_IS_STRONGER,
        "meaning": "predicted binding probability",
        "learned_from": "millipede probability in BED column 5",
    },
    "BinDNase": {
        "direction": HIGHER_IS_STRONGER,
        "meaning": "predicted binding probability",
        "learned_from": "bindnase probability in BED column 5",
    },
    "ACCESS-ATAC": {
        "direction": HIGHER_IS_STRONGER,
        "meaning": "-log10(p)",
        "learned_from": "pipeline score kind neg_log10_pvalue",
    },
    "ChromBPNet": {
        "direction": HIGHER_IS_STRONGER,
        "meaning": "Fi-NeMo hit coefficient",
        "learned_from": "pipeline score kind Fi-NeMo hit_coefficient",
    },
    "scPrinter": {
        "direction": HIGHER_IS_STRONGER,
        "meaning": "multi-scale TF binding score",
        "learned_from": "pipeline score kind scprinter_print_multiscale",
    },
}


def direction_for(caller: str) -> dict[str, str] | None:
    from .method_identity import canonical_method_id

    key = canonical_method_id(caller) or caller
    return SCORE_DIRECTION.get(key) or SCORE_DIRECTION.get(caller)

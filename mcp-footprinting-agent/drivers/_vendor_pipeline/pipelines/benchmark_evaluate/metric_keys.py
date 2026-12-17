"""Canonical per-TF / global evaluate metric keys with legacy (motif/denovo) aliases."""

from __future__ import annotations

from typing import Any

# Canonical collect keys (written to TSVs via metrics_for_collect).
COLLECT_PER_TF_METRIC_KEYS = (
    "auprc_per_tf",
    "auprc_per_tf_weighted",
    "precision_per_tf",
    "precision_per_tf_micro",
    "precision_per_tf_weighted",
    "recall_per_tf",
    "recall_per_tf_micro",
    "recall_per_tf_weighted",
    "f1_per_tf",
    "f1_per_tf_micro",
    "f1_per_tf_weighted",
)
COLLECT_GLOBAL_METRIC_KEYS = (
    "auprc_global",
    "precision_global",
    "recall_global",
    "f1_global",
)

DERIVED_PER_TF_METRIC_KEYS = (
    "auprc_per_tf_weighted",
    "precision_per_tf_micro",
    "precision_per_tf_weighted",
    "recall_per_tf_micro",
    "recall_per_tf_weighted",
    "f1_per_tf",
    "f1_per_tf_micro",
    "f1_per_tf_weighted",
)
DERIVED_GLOBAL_METRIC_KEYS = ("f1_global",)

# Legacy names (metrics.json / collect from older runs).
COLLECT_MOTIF_METRIC_KEYS = COLLECT_PER_TF_METRIC_KEYS
COLLECT_DENOVO_METRIC_KEYS = COLLECT_GLOBAL_METRIC_KEYS
DERIVED_MOTIF_METRIC_KEYS = DERIVED_PER_TF_METRIC_KEYS
DERIVED_DENOVO_METRIC_KEYS = DERIVED_GLOBAL_METRIC_KEYS

PER_TF_EVAL_UNIT = "footprint_v2"
MOTIF_EVAL_UNIT = PER_TF_EVAL_UNIT  # legacy alias

PER_TF_METRICS_TSV = "motif_metrics_per_tf.tsv"
MOTIF_METRICS_PER_TF_TSV = PER_TF_METRICS_TSV  # legacy filename on disk

# legacy -> canonical (scalar / counts keys).
PER_TF_SCALAR_ALIASES: dict[str, str] = {
    "auprc_motif": "auprc_per_tf",
    "auprc_motif_weighted": "auprc_per_tf_weighted",
    "auprc_motif_median": "auprc_per_tf_median",
    "precision_motif": "precision_per_tf",
    "precision_motif_median": "precision_per_tf_median",
    "precision_motif_micro": "precision_per_tf_micro",
    "precision_motif_weighted": "precision_per_tf_weighted",
    "recall_motif": "recall_per_tf",
    "recall_motif_median": "recall_per_tf_median",
    "recall_motif_micro": "recall_per_tf_micro",
    "recall_motif_weighted": "recall_per_tf_weighted",
    "f1_motif": "f1_per_tf",
    "f1_motif_median": "f1_per_tf_median",
    "f1_motif_micro": "f1_per_tf_micro",
    "f1_motif_weighted": "f1_per_tf_weighted",
    "counts_motif": "counts_per_tf",
    "n_tfs_motif_evaluated": "n_tfs_per_tf_evaluated",
    "motif_eval_skipped": "per_tf_eval_skipped",
    "motif_eval_skip_reason": "per_tf_eval_skip_reason",
    "motif_eval_unit": "per_tf_eval_unit",
    "motif_eval_mode": "per_tf_eval_mode",
}

PER_TF_DICT_ALIASES: dict[str, str] = {
    "auprc_motif_per_tf": "auprc_per_tf_by_tf",
    "precision_motif_per_tf": "precision_per_tf_by_tf",
    "recall_motif_per_tf": "recall_per_tf_by_tf",
    "n_regions_motif_per_tf": "n_regions_per_tf_by_tf",
    "n_gt_regions_motif_per_tf": "n_gt_regions_per_tf_by_tf",
    "motif_metrics_per_tf": "per_tf_metrics_by_tf",
}

GLOBAL_SCALAR_ALIASES: dict[str, str] = {
    "auprc_denovo": "auprc_global",
    "precision_denovo": "precision_global",
    "recall_denovo": "recall_global",
    "f1_denovo": "f1_global",
    "counts_denovo": "counts_global",
    "n_footprints_denovo": "n_footprints_global",
}

CANONICAL_TO_LEGACY_SCALAR: dict[str, str] = {
    **{v: k for k, v in PER_TF_SCALAR_ALIASES.items()},
    **{v: k for k, v in GLOBAL_SCALAR_ALIASES.items()},
}
CANONICAL_TO_LEGACY_DICT: dict[str, str] = {v: k for k, v in PER_TF_DICT_ALIASES.items()}
CANONICAL_DICT_KEYS = frozenset(PER_TF_DICT_ALIASES.values())


def metric_get(payload: dict[str, Any], canonical_key: str, default: Any = None) -> Any:
    """Read a metric using canonical or legacy key."""
    if not payload:
        return default
    if canonical_key in payload and payload[canonical_key] is not None:
        return payload[canonical_key]
    legacy = CANONICAL_TO_LEGACY_SCALAR.get(canonical_key)
    if legacy and legacy in payload and payload[legacy] is not None:
        return payload[legacy]
    if canonical_key in CANONICAL_DICT_KEYS:
        legacy_dict = CANONICAL_TO_LEGACY_DICT[canonical_key]
        if legacy_dict in payload and payload[legacy_dict] is not None:
            return payload[legacy_dict]
    return default


def per_tf_eval_skipped(payload: dict[str, Any]) -> bool:
    return bool(metric_get(payload, "per_tf_eval_skipped"))


def effective_auprc_per_tf_by_tf(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Per-TF AUPRC map from canonical/legacy keys or ``per_tf_metrics_by_tf`` rows."""
    direct = metric_get(payload, "auprc_per_tf_by_tf")
    if isinstance(direct, dict) and direct:
        return direct
    rows = metric_get(payload, "per_tf_metrics_by_tf")
    if not isinstance(rows, dict):
        return None
    inferred: dict[str, Any] = {}
    for tf, row in rows.items():
        if isinstance(row, dict) and row.get("auprc") is not None:
            inferred[str(tf)] = row["auprc"]
    return inferred or None


def stamp_evaluate_payload_compat(payload: dict[str, Any]) -> dict[str, Any]:
    """Ensure both canonical (per_tf/global) and legacy (motif/denovo) keys are present."""
    out = dict(payload)
    for legacy, canonical in (*PER_TF_SCALAR_ALIASES.items(), *GLOBAL_SCALAR_ALIASES.items()):
        if canonical in out and out[canonical] is not None:
            out.setdefault(legacy, out[canonical])
        elif legacy in out and out[legacy] is not None:
            out.setdefault(canonical, out[legacy])
    for legacy, canonical in PER_TF_DICT_ALIASES.items():
        if canonical in out and out[canonical] is not None:
            out.setdefault(legacy, out[canonical])
        elif legacy in out and out[legacy] is not None:
            out.setdefault(canonical, out[legacy])
    return out


def normalize_evaluate_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Prefer canonical keys internally (legacy copied only when canonical absent)."""
    out = stamp_evaluate_payload_compat(payload)
    for legacy, canonical in (*PER_TF_SCALAR_ALIASES.items(), *GLOBAL_SCALAR_ALIASES.items()):
        if out.get(canonical) is None and out.get(legacy) is not None:
            out[canonical] = out[legacy]
    for legacy, canonical in PER_TF_DICT_ALIASES.items():
        if out.get(canonical) is None and out.get(legacy) is not None:
            out[canonical] = out[legacy]
    return out
